#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

echo "========================================================="
echo "    AIOps Agente 1: Log & Metrics Analyzer (Local)       "
echo "========================================================="

export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

if ! kubectl cluster-info >/dev/null 2>&1; then
    echo "❌ Erro: Não foi possível conectar ao cluster Kubernetes local (Kind)."
    echo "Certifique-se de que o cluster está de pé com 'make local-up-simple' ou 'make local-up-distributed'."
    exit 1
fi

echo "🔍 Executando pre-check determinístico (sem custo de IA)..."

FOUND=false
SIGNALS=""

# 1. Checagem de Restarts de Pods
RESTARTS=$(kubectl get pods -n apps -o jsonpath='{range .items[*]}{.metadata.name}{": "}{range .status.containerStatuses[*]}{.restartCount}{" "}{end}{"\n"}{end}' | awk '{for(i=2;i<=NF;i++) if($i>0) sum+=$i} END {print sum+0}')
echo "📊 Restarts acumulados nos pods: ${RESTARTS:-0}"
if [ "${RESTARTS:-0}" -gt 0 ]; then
    FOUND=true
    SIGNALS="${SIGNALS}restart_count "
fi

# 2. Checagem de Pods em estado anômalo (CrashLoopBackOff, Error, OOMKilled)
ANOMALOUS_PODS=$(kubectl get pods -n apps --no-headers | grep -E 'CrashLoopBackOff|Error|OOMKilled' | awk '{print $1}' || true)
if [ -n "$ANOMALOUS_PODS" ]; then
    echo "⚠️ Pods em estado anômalo detectados: $ANOMALOUS_PODS"
    FOUND=true
    SIGNALS="${SIGNALS}pod_failure "
fi

# 3. Checagem de Métricas de 5xx via Prometheus API do OpenObserve
OO_URL="${AIOPS_PROMETHEUS_URL:-http://localhost:5080/api/default/prometheus}"
OO_USER="${AIOPS_OO_USER:-$(kubectl get secret openobserve-credentials -n observability -o jsonpath='{.data.root_user_email}' 2>/dev/null | base64 -d || echo "admin@example.com")}"
OO_PASS="${AIOPS_OO_PASS:-$(kubectl get secret openobserve-credentials -n observability -o jsonpath='{.data.root_user_password}' 2>/dev/null | base64 -d || true)}"
export AIOPS_OO_USER="${OO_USER}"
export AIOPS_OO_PASS="${OO_PASS}"

FIVEXX_RATE="0"
if [ -n "${OO_PASS}" ]; then
    FIVEXX_RATE=$(curl -s -u "${OO_USER}:${OO_PASS}" -G "${OO_URL}/api/v1/query" \
        --data-urlencode 'query=sum(rate(http_requests_total{status=~"5.."}[5m]))' 2>/dev/null \
        | jq -r '.data.result[0].value[1] // "0"' 2>/dev/null || echo "0")
fi

echo "📊 Taxa de erros HTTP 5xx (PromQL): ${FIVEXX_RATE}"
if awk -v val="${FIVEXX_RATE:-0}" 'BEGIN { exit !(val + 0 > 0) }'; then
    FOUND=true
    SIGNALS="${SIGNALS}http_5xx "
fi

# 4. Checagem de Logs de Erro/Panic recentes no Loki
LOKI_URL="${AIOPS_LOKI_URL:-http://localhost:3100}"
LOKI_ERRORS=$(curl -s -G "${LOKI_URL}/loki/api/v1/query_range" \
    --data-urlencode 'query={namespace="apps"} |~ "(?i)(error|panic)"' \
    --data-urlencode 'limit=10' 2>/dev/null \
    | jq '.data.result | length' 2>/dev/null || echo "0")

echo "📊 Ocorrências de erros críticos recentes no Loki: ${LOKI_ERRORS:-0}"
if [ "${LOKI_ERRORS:-0}" -gt 0 ]; then
    FOUND=true
    SIGNALS="${SIGNALS}loki_errors "
fi

FORCE=false
TARGET_APP=""
CONTEXT_HINT=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --force)
            FORCE=true
            shift
            ;;
        --app)
            TARGET_APP="$2"
            shift 2
            ;;
        --hint)
            CONTEXT_HINT="$2"
            shift 2
            ;;
        *)
            echo "Opção desconhecida: $1"
            echo "Uso: $0 [--force] [--app <nome-do-app>] [--hint \"texto da pista\"]"
            exit 1
            ;;
    esac
done

if [ "$FORCE" = "true" ]; then
    echo "⚡ Modo Laboratório: Execução forçada solicitada pelo operador humano."
    FOUND=true
    SIGNALS="${SIGNALS}manual_force "
fi

if [ -n "$TARGET_APP" ]; then
    echo "🎯 Alvo direcionado: ${TARGET_APP}"
    SIGNALS="${SIGNALS}target:${TARGET_APP} "
fi

echo "---------------------------------------------------------"
if [ "$FOUND" = "true" ]; then
    echo "🚨 Sinais de anomalia identificados pelo pre-check: ${SIGNALS}"
    echo "🤖 Acionando o modelo de IA para investigação e diagnóstico..."
    
    EXTRA_ARGS=()
    if [ -n "$TARGET_APP" ]; then
        EXTRA_ARGS+=(--app "$TARGET_APP")
    fi
    if [ -n "$CONTEXT_HINT" ]; then
        EXTRA_ARGS+=(--hint "$CONTEXT_HINT")
    fi
    if [ "$FORCE" = "true" ]; then
        EXTRA_ARGS+=(--force)
    fi

    python3 "${WORKSPACE_DIR}/agents/engine/agent_runner.py" \
        --role "log-analyzer" \
        --task-file "${WORKSPACE_DIR}/agents/log-analyzer/TASK.md" \
        --context "O pre-check detectou o(s) seguinte(s) sinal(is) no cluster local: ${SIGNALS}" \
        ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
else
    echo "✅ Nenhum sinal de anomalia recente no cluster. IA não acionada (consumo zero de recursos)."
    echo "💡 Dica: Para forçar investigação em modo laboratório/treinamento, use: $0 --force [--app <app>] [--hint <texto>]"
fi
echo "========================================================="
