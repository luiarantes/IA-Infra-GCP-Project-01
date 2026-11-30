import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import Any

import requests
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from google.cloud.pubsub_v1 import PublisherClient, SubscriberClient
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("service-worker")

PROJECT_ID = os.environ.get("PROJECT_ID", "aiops-local")
PUBSUB_TOPIC = os.environ.get("PUBSUB_TOPIC", "microservices-queue")
PUBSUB_SUBSCRIPTION = os.environ.get("PUBSUB_SUBSCRIPTION", "microservices-queue-worker-pull")
PUBSUB_EMULATOR_HOST = os.environ.get("PUBSUB_EMULATOR_HOST")
SERVICE_DOWNSTREAM_URL = os.environ.get("SERVICE_DOWNSTREAM_URL", "http://service-downstream:8080")
OTEL_EXPORTER_OTLP_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
OTEL_EXPORTER_OTLP_LOGS_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
ENABLE_CLOUD_TRACE = os.environ.get("ENABLE_CLOUD_TRACE", "true").lower() == "true"

resource = Resource.create({"service.name": "service-worker"})

# 1. Tracing OTel
provider = TracerProvider(resource=resource)

if OTEL_EXPORTER_OTLP_ENDPOINT:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    headers = {}
    if os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"):
        for h in os.environ["OTEL_EXPORTER_OTLP_HEADERS"].split(","):
            if "=" in h:
                k, v = h.split("=", 1)
                headers[k.strip()] = v.strip()
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=OTEL_EXPORTER_OTLP_ENDPOINT, headers=headers)))
    logger.info("Tracing OTel habilitado via OTLP: %s", OTEL_EXPORTER_OTLP_ENDPOINT)

if ENABLE_CLOUD_TRACE and PROJECT_ID != "aiops-local":
    try:
        from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter
        provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter(project_id=PROJECT_ID)))
        logger.info("Tracing OTel habilitado via CloudTraceSpanExporter (GCP)")
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar CloudTraceSpanExporter: %s", exc)

trace.set_tracer_provider(provider)
tracer = trace.get_tracer(__name__)

# 2. Logging OTel
logger_provider: Any = None
if OTEL_EXPORTER_OTLP_LOGS_ENDPOINT:
    try:
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        log_headers = {}
        if os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"):
            for h in os.environ["OTEL_EXPORTER_OTLP_HEADERS"].split(","):
                if "=" in h:
                    k, v = h.split("=", 1)
                    log_headers[k.strip()] = v.strip()

        logger_provider = LoggerProvider(resource=resource)
        set_logger_provider(logger_provider)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=OTEL_EXPORTER_OTLP_LOGS_ENDPOINT, headers=log_headers))
        )
        handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        logging.getLogger().addHandler(handler)
        logger.info("Logging OTel habilitado via OTLP: %s", OTEL_EXPORTER_OTLP_LOGS_ENDPOINT)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar OTLPLogExporter: %s", exc)

# 3. Continuous Profiling (Pyroscope)
PYROSCOPE_SERVER_ADDRESS = os.environ.get("PYROSCOPE_SERVER_ADDRESS")
if PYROSCOPE_SERVER_ADDRESS:
    try:
        import pyroscope

        pyroscope.configure(
            application_name="service-worker",
            server_address=PYROSCOPE_SERVER_ADDRESS,
            tags={"service_name": "service-worker"},
        )
        logger.info("Pyroscope continuous profiling habilitado: %s", PYROSCOPE_SERVER_ADDRESS)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar Pyroscope: %s", exc)

RequestsInstrumentor().instrument()

_thread_local = threading.local()
_sessions_lock = threading.Lock()
_sessions: list[requests.Session] = []
_subscriber_started = threading.Event()
_subscriber_failed = threading.Event()
_shutdown_requested = threading.Event()
_streaming_pull_future: Any = None


def _get_thread_session() -> requests.Session:
    session: requests.Session | None = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
        with _sessions_lock:
            _sessions.append(session)
    return session


def handle_message(message: Any) -> None:
    carrier = dict(message.attributes)
    ctx = propagate.extract(carrier)

    with tracer.start_as_current_span("service-worker.process_message", context=ctx):
        try:
            body = json.loads(message.data.decode("utf-8"))
            request_id = body.get("request_id")
            logger.info("mensagem recebida: %s", request_id)

            response = _get_thread_session().post(
                f"{SERVICE_DOWNSTREAM_URL}/process",
                json=body,
                timeout=5,
            )
            response.raise_for_status()
            logger.info("resultado do service-downstream para %s: %s", request_id, response.json())

            message.ack()
        except Exception:
            logger.exception("falha ao processar mensagem, nack para retry")
            message.nack()


def _iniciar_subscriber() -> None:
    global _streaming_pull_future
    from google.api_core.exceptions import AlreadyExists

    subscriber: SubscriberClient | None = None
    streaming_pull_future: Any = None
    try:
        subscriber = SubscriberClient()
        subscription_path = subscriber.subscription_path(PROJECT_ID, PUBSUB_SUBSCRIPTION)

        if PUBSUB_EMULATOR_HOST:
            publisher = PublisherClient()
            topic_path = publisher.topic_path(PROJECT_ID, PUBSUB_TOPIC)
            for tentativa in range(1, 16):
                if _shutdown_requested.is_set():
                    return
                try:
                    try:
                        publisher.create_topic(request={"name": topic_path})
                    except AlreadyExists:
                        pass
                    try:
                        subscriber.create_subscription(request={"name": subscription_path, "topic": topic_path})
                    except AlreadyExists:
                        pass
                    break
                except Exception as exc:
                    logger.warning("Tentativa %d/15 conectando ao emulador Pub/Sub: %s", tentativa, exc)
                    _shutdown_requested.wait(2.0)
            else:
                raise RuntimeError("Emulador Pub/Sub indisponível após 15 tentativas.")

        streaming_pull_future = subscriber.subscribe(subscription_path, callback=handle_message)
        _streaming_pull_future = streaming_pull_future
        _subscriber_started.set()
        logger.info("subscriber iniciado em %s", subscription_path)
        streaming_pull_future.result()
    except Exception:
        if _shutdown_requested.is_set():
            logger.info("streaming pull encerrado de forma limpa durante shutdown")
        else:
            logger.exception("subscriber encerrado inesperadamente; marcando worker como nao saudavel")
            _subscriber_failed.set()
    finally:
        _subscriber_started.clear()
        if streaming_pull_future is not None:
            streaming_pull_future.cancel()
        if subscriber is not None:
            subscriber.close()


@asynccontextmanager
async def lifespan(_application: FastAPI):
    thread = threading.Thread(target=_iniciar_subscriber, daemon=True)
    thread.start()
    try:
        yield
    finally:
        _shutdown_requested.set()
        _subscriber_started.clear()
        if _streaming_pull_future is not None:
            _streaming_pull_future.cancel()
        with _sessions_lock:
            for session in _sessions:
                session.close()
            _sessions.clear()
        provider.shutdown()
        if logger_provider is not None:
            logger_provider.shutdown()


app = FastAPI(title="service-worker", lifespan=lifespan)
FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")


@app.get("/healthz")
async def healthz():
    if _subscriber_failed.is_set():
        return JSONResponse(content={"status": "unhealthy"}, status_code=503)
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    if not _subscriber_started.is_set():
        return JSONResponse(content={"status": "not ready"}, status_code=503)
    return {"status": "ok"}
