import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, status
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_fastapi_instrumentator import Instrumentator

SERVICE_NAME = os.getenv("SERVICE_NAME", "sample-microservice")
OTEL_ENDPOINT = os.getenv(
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "http://otel-collector.observability:4318/v1/traces",
)
OTEL_LOGS_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
PYROSCOPE_SERVER_ADDRESS = os.getenv("PYROSCOPE_SERVER_ADDRESS")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "service": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


# Configurar Logging Estruturado com serializacao JSON segura
root_handler = logging.StreamHandler()
root_handler.setFormatter(JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[root_handler], force=True)
logger = logging.getLogger(SERVICE_NAME)

# Configurar OpenTelemetry Tracing
resource = Resource.create({"service.name": SERVICE_NAME})
provider = TracerProvider(resource=resource)
if OTEL_ENDPOINT:
    processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=OTEL_ENDPOINT))
    provider.add_span_processor(processor)
trace.set_tracer_provider(provider)
tracer = trace.get_tracer(SERVICE_NAME)

# Configurar OpenTelemetry Logging (OTLP) quando endpoint estiver configurado
logger_provider: Any = None
if OTEL_LOGS_ENDPOINT:
    try:
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        logger_provider = LoggerProvider(resource=resource)
        set_logger_provider(logger_provider)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=OTEL_LOGS_ENDPOINT))
        )
        logging.getLogger().addHandler(LoggingHandler(level=logging.INFO, logger_provider=logger_provider))
        logger.info("Logging OTel habilitado via OTLP: %s", OTEL_LOGS_ENDPOINT)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar OTLPLogExporter: %s", exc)

# Configurar Continuous Profiling (Pyroscope) quando endereco estiver configurado
if PYROSCOPE_SERVER_ADDRESS:
    try:
        import pyroscope

        pyroscope.configure(
            application_name=SERVICE_NAME,
            server_address=PYROSCOPE_SERVER_ADDRESS,
            tags={"service_name": SERVICE_NAME},
        )
        logger.info("Pyroscope continuous profiling habilitado: %s", PYROSCOPE_SERVER_ADDRESS)
    except Exception as exc:
        logger.warning("Nao foi possivel inicializar Pyroscope: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("Iniciando servico %s...", SERVICE_NAME)
    try:
        yield
    finally:
        logger.info("Finalizando servico %s...", SERVICE_NAME)
        provider.shutdown()
        if logger_provider is not None:
            logger_provider.shutdown()


app = FastAPI(title=SERVICE_NAME, lifespan=lifespan)

# Instrumentar métricas Prometheus em /metrics
Instrumentator().instrument(app).expose(app, endpoint="/metrics")

# Instrumentar tracing automático excluindo probes
FastAPIInstrumentor.instrument_app(
    app,
    tracer_provider=provider,
    excluded_urls="healthz,readyz,metrics",
)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz():
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz():
    return {"status": "ready", "service": SERVICE_NAME}


@app.get("/api/v1/data")
async def get_data():
    with tracer.start_as_current_span("process_data_operation"):
        logger.info("Processando requisicao na rota /api/v1/data")
        return {
            "message": "Dados processados com sucesso!",
            "service": SERVICE_NAME,
            "version": "1.0.1",
        }
