import json
import logging
import os
import threading
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from google.cloud.pubsub_v1 import PublisherClient
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("service-api")

PROJECT_ID = os.environ.get("PROJECT_ID", "aiops-local")
PUBSUB_TOPIC = os.environ.get("PUBSUB_TOPIC", "microservices-queue")
PUBSUB_EMULATOR_HOST = os.environ.get("PUBSUB_EMULATOR_HOST")
OTEL_EXPORTER_OTLP_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
OTEL_EXPORTER_OTLP_LOGS_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
ENABLE_CLOUD_TRACE = os.environ.get("ENABLE_CLOUD_TRACE", "true").lower() == "true"

resource = Resource.create({"service.name": "service-api"})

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
            application_name="service-api",
            server_address=PYROSCOPE_SERVER_ADDRESS,
            tags={"service_name": "service-api"},
        )
        logger.info("Pyroscope continuous profiling habilitado: %s", PYROSCOPE_SERVER_ADDRESS)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar Pyroscope: %s", exc)

_publisher_lock = threading.Lock()
_publisher: PublisherClient | None = None
_topic_path: str | None = None


def _get_publisher() -> tuple[PublisherClient, str]:
    global _publisher, _topic_path
    if _publisher is not None and _topic_path is not None:
        return _publisher, _topic_path
    with _publisher_lock:
        if _publisher is None:
            client = PublisherClient()
            path = client.topic_path(PROJECT_ID, PUBSUB_TOPIC)
            if PUBSUB_EMULATOR_HOST:
                try:
                    client.create_topic(request={"name": path})
                    logger.info("Tópico criado no emulador Pub/Sub: %s", path)
                except Exception as exc:
                    logger.debug("Tópico já existente ou aguardando criação: %s", exc)
            _publisher = client
            _topic_path = path
    assert _publisher is not None and _topic_path is not None
    return _publisher, _topic_path


@asynccontextmanager
async def lifespan(_application: FastAPI):
    try:
        yield
    finally:
        provider.shutdown()
        if logger_provider is not None:
            logger_provider.shutdown()


app = FastAPI(title="service-api", lifespan=lifespan)
FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    return {"status": "ok"}


@app.post("/work")
def work(payload: dict | None = None):
    request_id = str(uuid.uuid4())
    message = {"request_id": request_id, "payload": payload or {}}

    # Injeta traceparent atual nos atributos da mensagem Pub/Sub
    carrier: dict[str, str] = {}
    propagate.inject(carrier)

    publisher, topic_path = _get_publisher()
    future = publisher.publish(topic_path, json.dumps(message).encode("utf-8"), **carrier)
    future.result(timeout=10)

    logger.info("mensagem publicada: %s", request_id)
    return JSONResponse(
        content={"status": "accepted", "request_id": request_id},
        status_code=202,
    )
