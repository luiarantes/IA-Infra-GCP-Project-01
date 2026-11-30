import json
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gateway")

SERVICE_API_URL = os.environ.get("SERVICE_API_URL", "http://service-api:8080")
BUSCACEP_API_URL = os.environ.get("BUSCACEP_API_URL", "http://buscacep-api:80")
PROJECT_ID = os.environ.get("PROJECT_ID", "aiops-local")

OTEL_EXPORTER_OTLP_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
OTEL_EXPORTER_OTLP_LOGS_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
ENABLE_CLOUD_TRACE = os.environ.get("ENABLE_CLOUD_TRACE", "true").lower() == "true"

MAX_WORK_PAYLOAD_BYTES = 65536
CEP_PATTERN = re.compile(r"^\d{5}-?\d{3}$")

resource = Resource.create({"service.name": "gateway"})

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
            application_name="gateway",
            server_address=PYROSCOPE_SERVER_ADDRESS,
            tags={"service_name": "gateway"},
        )
        logger.info("Pyroscope continuous profiling habilitado: %s", PYROSCOPE_SERVER_ADDRESS)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar Pyroscope: %s", exc)

HTTPXClientInstrumentor().instrument()


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.http_client = httpx.AsyncClient(
        timeout=10.0,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )
    try:
        yield
    finally:
        await application.state.http_client.aclose()
        provider.shutdown()
        if logger_provider is not None:
            logger_provider.shutdown()


app = FastAPI(title="gateway", lifespan=lifespan)
FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    return {"status": "ok"}


@app.post("/work")
async def work(request: Request):
    span = trace.get_current_span()
    trace_id = format(span.get_span_context().trace_id, "032x")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_WORK_PAYLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Payload excede limite de 64 KB")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Cabecalho Content-Length invalido") from exc

    raw_body = await request.body()
    if len(raw_body) > MAX_WORK_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload excede limite de 64 KB")

    payload: dict[str, Any] = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Payload JSON invalido") from exc
        if parsed is not None:
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=422, detail="Payload deve ser um objeto JSON")
            payload = parsed

    shared_client: httpx.AsyncClient | None = getattr(request.app.state, "http_client", None)
    try:
        if shared_client is not None:
            response = await shared_client.post(f"{SERVICE_API_URL}/work", json=payload, timeout=5.0)
        else:
            async with httpx.AsyncClient(timeout=5.0) as fallback_client:
                response = await fallback_client.post(f"{SERVICE_API_URL}/work", json=payload)
    except httpx.HTTPError as exc:
        logger.error("falha ao chamar service-api: %s", exc)
        raise HTTPException(status_code=502, detail="service-api indisponivel") from exc

    try:
        body = response.json()
    except Exception:
        body = {"detail": response.text}
    logger.info("trace_id=%s request_id=%s", trace_id, body.get("request_id") if isinstance(body, dict) else None)

    return JSONResponse(content=body, status_code=response.status_code)


@app.get("/api/cep/{cep}")
async def get_cep(cep: str, request: Request):
    if not CEP_PATTERN.fullmatch(cep):
        raise HTTPException(
            status_code=400,
            detail="CEP invalido. Informe 8 digitos (ex: 01001000 ou 01001-000).",
        )

    span = trace.get_current_span()
    trace_id = format(span.get_span_context().trace_id, "032x")

    shared_client: httpx.AsyncClient | None = getattr(request.app.state, "http_client", None)
    try:
        if shared_client is not None:
            response = await shared_client.get(f"{BUSCACEP_API_URL}/api/cep/{cep}", timeout=10.0)
        else:
            async with httpx.AsyncClient(timeout=10.0) as fallback_client:
                response = await fallback_client.get(f"{BUSCACEP_API_URL}/api/cep/{cep}")
    except httpx.HTTPError as exc:
        logger.error("falha ao chamar buscacep-api: %s", exc)
        raise HTTPException(status_code=502, detail="buscacep-api indisponivel") from exc

    logger.info("trace_id=%s rota=/api/cep/%s status=%s", trace_id, cep, response.status_code)
    try:
        body = response.json()
    except Exception:
        body = {"detail": response.text}

    return JSONResponse(content=body, status_code=response.status_code)

