#!/usr/bin/env python3
"""
AIOps Agent Runner Engine
Motor de execução para agentes de Self-Healing (Log Analyzer, PR Creator & Evaluator).
Executa inferência privada via Ollama (ex: qwen2.5-coder:7b) utilizando apenas
a biblioteca padrão do Python (zero dependências externas / zero pip install).
"""

import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Configurações padrão via variáveis de ambiente
AI_PROVIDER = os.getenv("AIOPS_AI_PROVIDER", "ollama").strip().lower()
OLLAMA_HOST = os.getenv("AIOPS_OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("AIOPS_OLLAMA_MODEL", "qwen2.5-coder:7b")
PROMETHEUS_URL = os.getenv("AIOPS_PROMETHEUS_URL", "http://localhost:5080/api/default/prometheus")
LOKI_URL = os.getenv("AIOPS_LOKI_URL", "http://localhost:3100")
LOCAL_TRACKER = os.getenv("AIOPS_LOCAL_TRACKER", "github")
AIOPS_ENV = os.getenv("AIOPS_ENV", "gcp")
WORKSPACE_DIR = os.path.realpath(
    os.getenv("AIOPS_WORKSPACE_DIR", os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))
)
OLLAMA_TIMEOUT = int(os.getenv("AIOPS_OLLAMA_TIMEOUT", "300"))


def _resolve_workspace_path(file_path: str) -> str | None:
    """Resolve um caminho relativo ou absoluto garantindo permanência estrita em WORKSPACE_DIR."""
    if not file_path:
        return None
    candidate = file_path if os.path.isabs(file_path) else os.path.join(WORKSPACE_DIR, file_path)
    resolved = os.path.realpath(candidate)
    try:
        if os.path.commonpath([WORKSPACE_DIR, resolved]) != WORKSPACE_DIR:
            return None
    except ValueError:
        return None
    return resolved


def _load_openobserve_credentials() -> tuple[str, str]:
    """Obtém credenciais do OpenObserve via env ou dinamicamente via Kubernetes Secret."""
    oo_user = os.getenv("AIOPS_OO_USER", "").strip()
    oo_pass = os.getenv("AIOPS_OO_PASS", "").strip()
    if oo_user and oo_pass:
        return oo_user, oo_pass

    try:
        if not oo_user:
            user_res = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "secret",
                    "openobserve-credentials",
                    "-n",
                    "observability",
                    "-o",
                    "jsonpath={.data.root_user_email}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if user_res.returncode == 0 and user_res.stdout.strip():
                oo_user = base64.b64decode(user_res.stdout.strip()).decode("utf-8")

        if not oo_pass:
            pass_res = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "secret",
                    "openobserve-credentials",
                    "-n",
                    "observability",
                    "-o",
                    "jsonpath={.data.root_user_password}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if pass_res.returncode == 0 and pass_res.stdout.strip():
                oo_pass = base64.b64decode(pass_res.stdout.strip()).decode("utf-8")
    except Exception:
        pass

    return oo_user or "admin@example.com", oo_pass


def _extract_tool_call(content: str) -> dict[str, Any] | None:
    """Extrai o primeiro objeto JSON de chamada de ferramenta (suporta blocos aninhados)."""
    fenced_matches = re.findall(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL)
    decoder = json.JSONDecoder()

    for block in fenced_matches:
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict) and "tool" in parsed:
                return parsed
        except json.JSONDecodeError:
            pass

    idx = 0
    while idx < len(content):
        brace_pos = content.find("{", idx)
        if brace_pos == -1:
            break
        try:
            parsed, end_pos = decoder.raw_decode(content, brace_pos)
            if isinstance(parsed, dict) and "tool" in parsed:
                return parsed
            idx = max(end_pos, brace_pos + 1)
        except json.JSONDecodeError:
            idx = brace_pos + 1

    return None


class ToolRegistry:
    """Implementa as ferramentas seguras disponibilizadas ao agente."""

    @staticmethod
    def kubectl_inspect(command: str) -> str:
        """Executa comandos de leitura do Kubernetes (get, describe, logs, top) sem acesso a secrets nem flags perigosas."""
        allowed_verbs = {"get", "describe", "logs", "top", "cluster-info"}
        try:
            parts = shlex.split(command.strip())
        except ValueError as exc:
            return f"Erro ao interpretar comando kubectl: {exc}"

        if not parts or parts[0] not in allowed_verbs:
            return f"Erro: Apenas comandos de leitura {sorted(allowed_verbs)} são permitidos via kubectl_inspect."

        blocked_flags = {
            "--raw",
            "--server",
            "-s",
            "--kubeconfig",
            "--token",
            "--token-file",
            "--client-key",
            "--client-certificate",
            "--certificate-authority",
            "--context",
            "--cluster",
            "--user",
            "-f",
            "--filename",
            "--follow",
            "-k",
            "--kustomize",
        }
        blocked_resources = {"secret", "secrets", "sec"}

        for token in parts[1:]:
            lower_tok = token.lower()
            flag_name = lower_tok.split("=", 1)[0]
            if flag_name in blocked_flags:
                return f"Erro: Flag '{flag_name}' não é permitida via kubectl_inspect."
            if lower_tok.startswith("-") and not lower_tok.startswith("--") and lower_tok[:2] in {"-s", "-f", "-k"}:
                return f"Erro: Flag curta '{lower_tok[:2]}' não é permitida via kubectl_inspect."
            if not lower_tok.startswith("-"):
                for item in lower_tok.split(","):
                    res_type = item.split("/", 1)[0].split(".", 1)[0]
                    if res_type in blocked_resources:
                        return "Erro: Acesso a Secrets não é permitido via kubectl_inspect."

        try:
            full_cmd = ["kubectl", *parts]
            result = subprocess.run(full_cmd, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                return f"Erro (código {result.returncode}): {result.stderr.strip()}"
            return result.stdout.strip() or "Nenhuma saída retornada."
        except Exception as exc:
            return f"Exceção ao executar kubectl: {exc}"

    @staticmethod
    def query_prometheus(promql: str) -> str:
        """Consulta métricas na API padrão do Prometheus (/api/v1/query) suportada por OpenObserve, GMP e AMP."""
        params = urllib.parse.urlencode({"query": promql})
        url = f"{PROMETHEUS_URL}/api/v1/query?{params}"
        req = urllib.request.Request(url, method="GET")

        if "5080" in PROMETHEUS_URL:
            oo_user, oo_pass = _load_openobserve_credentials()
            if not oo_pass:
                return (
                    "Erro: Credenciais do OpenObserve não encontradas. "
                    "Configure AIOPS_OO_PASS ou garanta acesso ao Secret openobserve-credentials."
                )
            creds = base64.b64encode(f"{oo_user}:{oo_pass}".encode()).decode("utf-8")
            req.add_header("Authorization", f"Basic {creds}")

        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                if response.status != 200:
                    return f"Erro HTTP {response.status}: {response.read().decode('utf-8')}"
                data = json.loads(response.read().decode("utf-8"))
                results = data.get("data", {}).get("result", [])
                if not results:
                    return "Nenhum ponto de métrica retornado para a query."
                formatted = []
                for item in results[:10]:
                    metric = item.get("metric", {})
                    val = item.get("value", [None, None])
                    formatted.append(f"Métrica: {metric} -> Valor: {val[1]}")
                return "\n".join(formatted)
        except urllib.error.URLError as exc:
            return f"Falha ao consultar Prometheus ({url}): {exc}"
        except Exception as exc:
            return f"Exceção na consulta Prometheus: {exc}"

    @staticmethod
    def scrape_pod_metrics(pod_name: str, port: int = 8000, namespace: str = "apps") -> str:
        """Coleta o /metrics diretamente do pod via Kubelet Raw Proxy (zero dependência de backend)."""
        if not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", pod_name) or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", namespace):
            return "Erro: Nome de pod ou namespace inválido."
        try:
            port_int = int(port)
            if not (1 <= port_int <= 65535):
                return "Erro: Porta inválida (deve estar entre 1 e 65535)."
            raw_path = f"/api/v1/namespaces/{namespace}/pods/{pod_name}:{port_int}/proxy/metrics"
            cmd = ["kubectl", "get", "--raw", raw_path]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if result.returncode != 0:
                return f"Erro ao coletar métricas do pod {pod_name}: {result.stderr.strip()}"
            lines = [line for line in result.stdout.splitlines() if not line.startswith("#") and line.strip()]
            return "\n".join(lines[:60]) or "Nenhuma métrica encontrada."
        except Exception as exc:
            return f"Exceção no Kubelet proxy: {exc}"

    @staticmethod
    def query_loki_logs(query: str, limit: int = 50) -> str:
        """Consulta logs estruturados no Loki (/loki/api/v1/query_range)."""
        params = urllib.parse.urlencode({"query": query, "limit": str(limit)})
        url = f"{LOKI_URL}/loki/api/v1/query_range?{params}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                if response.status != 200:
                    return f"Erro HTTP {response.status}: {response.read().decode('utf-8')}"
                data = json.loads(response.read().decode("utf-8"))
                streams = data.get("data", {}).get("result", [])
                if not streams:
                    return "Nenhum log encontrado para a query."
                logs = []
                for stream in streams:
                    stream_labels = stream.get("stream", {})
                    for entry in stream.get("values", []):
                        line = entry[1]
                        logs.append(f"[{stream_labels.get('service_name', 'app')}] {line.strip()}")
                return "\n".join(logs[-limit:])
        except Exception as exc:
            return f"Falha ao consultar Loki: {exc}"

    @staticmethod
    def read_file(file_path: str) -> str:
        """Lê o conteúdo de um arquivo não-sensível dentro do workspace do repositório."""
        abs_path = _resolve_workspace_path(file_path)
        if not abs_path:
            return "Erro: Caminho fora do workspace permitido."
        rel_path = os.path.relpath(abs_path, WORKSPACE_DIR).replace("\\", "/")
        rel_parts = rel_path.split("/")
        base_name = rel_parts[-1]
        blocked_dirs = {".git", "notas-privadas", ".ground-truth", ".agents", ".gemini", ".claude"}
        blocked_files = {".env", "GEMINI.md", "CLAUDE.md", "AGENTS.md"}
        if (
            bool(blocked_dirs.intersection(rel_parts))
            or base_name in blocked_files
            or base_name.startswith(".env.")
            or ".tfstate" in base_name
            or base_name.endswith(".tfvars")
            or base_name.endswith("-key.json")
            or base_name.endswith("-credentials.json")
            or (base_name.startswith("service-account") and base_name.endswith(".json"))
        ):
            return "Erro: Leitura de arquivos sensíveis ou internos não é permitida."
        if not os.path.isfile(abs_path):
            return f"Erro: Arquivo {file_path} não encontrado."
        try:
            with open(abs_path, encoding="utf-8") as handle:
                return handle.read()
        except Exception as exc:
            return f"Erro ao ler arquivo: {exc}"

    @staticmethod
    def apply_patch(file_path: str, new_content: str) -> str:
        """Atualiza manifestos declarativos existentes em apps/ ou observability/ (respeitando arquivos protegidos)."""
        abs_path = _resolve_workspace_path(file_path)
        if not abs_path:
            return "Erro: Caminho fora do workspace permitido."
        rel_path = os.path.relpath(abs_path, WORKSPACE_DIR).replace("\\", "/")
        if not (rel_path.startswith("apps/") or rel_path.startswith("observability/")):
            return "Erro: Alterações permitidas estritamente em apps/ ou observability/."
        if rel_path.startswith("apps/sample-app/") or rel_path == "observability/podmonitoring.yaml":
            return "Erro: Arquivo protegido pela política de integridade do repositório."
        if not rel_path.endswith((".yaml", ".yml", ".json")):
            return "Erro: Apenas manifestos declarativos (.yaml, .yml, .json) podem ser alterados automaticamente."
        if not os.path.isfile(abs_path):
            return (
                f"Erro: Arquivo '{rel_path}' não existe neste repositório. "
                "Não crie arquivos novos (se o serviço pertencer a outro repo como BuscaCEP, use 'comment_issue')."
            )
        try:
            with open(abs_path, "w", encoding="utf-8") as handle:
                handle.write(new_content)
            return f"Sucesso: Arquivo {rel_path} atualizado com sucesso."
        except Exception as exc:
            return f"Erro ao gravar arquivo: {exc}"

    @staticmethod
    def _normalize_labels(labels: Any, default_label: str) -> list[str]:
        if isinstance(labels, str):
            res = [x.strip() for x in labels.split(",") if x.strip()]
        elif isinstance(labels, (list, tuple)):
            res = [str(x).strip() for x in labels if str(x).strip()]
        else:
            res = []
        if default_label and default_label not in res:
            res.append(default_label)
        if AIOPS_ENV == "local" and "env:local" not in res:
            res.append("env:local")
        return res

    @staticmethod
    def create_issue(title: str, body: str, labels: Any) -> str:
        """Cria uma GitHub Issue (ou salva em agents/findings/ se modo file/offline)."""
        norm_labels = ToolRegistry._normalize_labels(labels, "agent-finding")
        if LOCAL_TRACKER == "file":
            return ToolRegistry.create_issue_local_fallback(title, body, norm_labels, "Modo file configurado")
        try:
            for label in norm_labels:
                subprocess.run(["gh", "label", "create", label, "--force"], cwd=WORKSPACE_DIR, capture_output=True)

            cmd = ["gh", "issue", "create", "--title", title, "--body", body]
            for label in norm_labels:
                cmd.extend(["--label", label])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, cwd=WORKSPACE_DIR)
            if res.returncode != 0:
                return ToolRegistry.create_issue_local_fallback(title, body, norm_labels, res.stderr)
            created_url = res.stdout.strip()
            num_match = re.search(r"/issues/(\d+)$", created_url)
            if num_match:
                print(f"AIOPS_CREATED_ISSUE={num_match.group(1)}")
            return f"GitHub Issue criada com sucesso: {created_url}"
        except Exception as exc:
            return ToolRegistry.create_issue_local_fallback(title, body, norm_labels, str(exc))

    @staticmethod
    def create_issue_local_fallback(title: str, body: str, labels: list[str], err: str) -> str:
        findings_dir = os.path.join(WORKSPACE_DIR, "agents/findings")
        os.makedirs(findings_dir, exist_ok=True)
        existing_ids = []
        for entry in os.listdir(findings_dir):
            match = re.fullmatch(r"issue-(\d+)\.md", entry)
            if match:
                existing_ids.append(int(match.group(1)))
        issue_id = max(existing_ids, default=0) + 1
        issue_file = os.path.join(findings_dir, f"issue-{issue_id}.md")
        with open(issue_file, "w", encoding="utf-8") as handle:
            handle.write(f"# {title}\n\n**Labels**: {', '.join(labels)}\n\n{body}\n")
        return f"Issue registrada localmente em: {issue_file} (ID: {issue_id}). [Info: {err.strip()}]"

    @staticmethod
    def comment_issue(issue_number: int, body: str) -> str:
        """Registra um comentário técnico na Issue (usado quando não há alteração necessária no Git)."""
        if LOCAL_TRACKER != "file":
            try:
                res = subprocess.run(
                    ["gh", "issue", "comment", str(issue_number), "--body", body],
                    cwd=WORKSPACE_DIR,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if res.returncode == 0:
                    return f"Comentário registrado com sucesso na Issue #{issue_number}."
            except Exception:
                pass

        local_file = os.path.join(WORKSPACE_DIR, f"agents/findings/issue-{issue_number}.md")
        os.makedirs(os.path.dirname(local_file), exist_ok=True)
        with open(local_file, "a", encoding="utf-8") as handle:
            handle.write(f"\n---\n## Comentário do Agente\n\n{body}\n")
        return f"Comentário registrado localmente em: {local_file} (Issue #{issue_number})."

    @staticmethod
    def calculate_risk_score(diff_text: str, modified_files: list[str], untracked_lines: int = 0) -> tuple[int, str, str]:
        """Calcula um score determinístico de risco (0-100) analisando apenas linhas alteradas."""
        file_type_score = 10
        file_desc = "Manifestos declarativos (.yaml/.json)"
        if any(f.endswith(".py") for f in modified_files):
            file_type_score = 40
            file_desc = "Código-fonte executável Python (.py)"

        changed_lines = [
            line[1:]
            for line in diff_text.splitlines()
            if (line.startswith("+") or line.startswith("-"))
            and not (line.startswith("+++") or line.startswith("---"))
        ]
        changed_lower = "\n".join(changed_lines).lower()

        nature_score = 15
        nature_desc = "Configuração Geral"
        if any(term in changed_lower for term in ["env:", "command:", "args:", "volumemounts:", "volumes:", "image:"]):
            nature_score = 25
            nature_desc = "Alteração Estrutural de Runtime (Env / Volumes / Imagem)"
        elif any(term in changed_lower for term in ["resources:", "limits:", "requests:", "livenessprobe:", "readinessprobe:", "startupprobe:", "periodseconds:", "memory:", "cpu:"]):
            nature_score = 10
            nature_desc = "Ajuste Operacional de Recursos ou Healthcheck Probes"

        service_score = 15
        service_desc = "Serviço Padrão"
        joined_files = " ".join(modified_files).lower()
        if "gateway" in joined_files:
            service_score = 25
            service_desc = "gateway (Ingress / Ponto de Entrada Crítico)"
        elif "service-api" in joined_files or "buscacep-api" in joined_files:
            service_score = 20
            service_desc = "Core API (Processamento Central)"
        elif "service-worker" in joined_files or "buscacep-worker" in joined_files:
            service_score = 15
            service_desc = "Worker Assíncrono (Fila Pub/Sub)"
        elif "service-downstream" in joined_files:
            service_score = 10
            service_desc = "Downstream Helper Service"

        diff_lines = len(changed_lines) + untracked_lines
        if diff_lines <= 10:
            diff_score = 5
            diff_desc = f"{diff_lines} linhas alteradas (Diff Mínimo)"
        elif diff_lines <= 30:
            diff_score = 15
            diff_desc = f"{diff_lines} linhas alteradas (Diff Moderado)"
        else:
            diff_score = 30
            diff_desc = f"{diff_lines} linhas alteradas (Diff Amplo)"

        total_score = min(100, file_type_score + nature_score + service_score + diff_score)

        if total_score < 30:
            risk_label = "risk:low"
            risk_badge = "🟢 Baixo Risco (risk:low)"
        elif total_score <= 60:
            risk_label = "risk:medium"
            risk_badge = "🟡 Médio Risco (risk:medium)"
        else:
            risk_label = "risk:high"
            risk_badge = "🔴 Alto Risco (risk:high)"

        report = f"""
### 🛡️ Avaliação Determinística de Risco (Blast Radius)

| Critério | Avaliação | Pontos |
| :--- | :--- | :--- |
| **Tipo de Arquivo** | {file_desc} | +{file_type_score} pts |
| **Natureza do Patch** | {nature_desc} | +{nature_score} pts |
| **Criticidade do Componente** | {service_desc} | +{service_score} pts |
| **Volume de Modificações** | {diff_desc} | +{diff_score} pts |
| **Score Total de Risco** | **{total_score} / 100** | **{risk_badge}** |

> [!NOTE]
> **Human-in-the-Loop Inviolável**: Esta pontuação é estritamente informativa para orientar a revisão. O PR requer 100% de conferência e aprovação humana antes de qualquer deploy no cluster.
"""
        return total_score, risk_label, report

    @staticmethod
    def create_git_pr(branch_name: str, commit_msg: str, pr_title: str, pr_body: str, labels: Any) -> str:
        """Cria uma branch git agent-fix/*, commita o arquivo corrigido e abre PR com score de risco (sem [skip ci])."""
        if not re.fullmatch(r"agent-fix/[a-zA-Z0-9._-]+", branch_name.strip()):
            return "Erro: branch_name inválido. Deve seguir estritamente o padrão 'agent-fix/<identificador>'."
        branch_name = branch_name.strip()
        norm_labels = ToolRegistry._normalize_labels(labels, "agent-fix")
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain", "apps/", "observability/"],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
            )
            if not status.stdout.strip():
                return (
                    "Erro: Nenhum arquivo foi modificado em apps/ ou observability/. "
                    "Chame 'read_file' e 'apply_patch' antes de 'create_git_pr', ou use 'comment_issue' "
                    "se nenhuma alteração no Git for necessária."
                )

            diff_res = subprocess.run(
                ["git", "diff", "apps/", "observability/"],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
            )
            status_lines = [line for line in status.stdout.splitlines() if line.strip()]
            mod_files = [line[3:].strip() for line in status_lines]

            untracked_lines = 0
            for line in status_lines:
                if line.startswith("??"):
                    rel_file = line[3:].strip()
                    abs_file = _resolve_workspace_path(rel_file)
                    if abs_file and os.path.isfile(abs_file):
                        with open(abs_file, encoding="utf-8", errors="ignore") as handle:
                            untracked_lines += sum(1 for _ in handle)

            score, risk_label, risk_report = ToolRegistry.calculate_risk_score(
                diff_res.stdout,
                mod_files,
                untracked_lines=untracked_lines,
            )

            if risk_label not in norm_labels:
                norm_labels.append(risk_label)

            full_pr_body = f"{pr_body.strip()}\n\n{risk_report}"

            subprocess.run(["git", "checkout", "-B", branch_name], cwd=WORKSPACE_DIR, check=True, capture_output=True)
            subprocess.run(["git", "add", "apps/", "observability/"], cwd=WORKSPACE_DIR, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", commit_msg], cwd=WORKSPACE_DIR, check=True, capture_output=True)

            if LOCAL_TRACKER == "file":
                return f"Branch {branch_name} criada e commitada com sucesso no Git local (modo offline ativo). Score de risco: {score} ({risk_label})."

            push_res = subprocess.run(
                ["git", "push", "-u", "origin", branch_name, "--force"],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
            )
            if push_res.returncode != 0:
                return f"Erro: Push remoto indisponível para '{branch_name}': {push_res.stderr.strip()}"

            for label in norm_labels:
                subprocess.run(["gh", "label", "create", label, "--force"], cwd=WORKSPACE_DIR, capture_output=True)

            pr_cmd = [
                "gh",
                "pr",
                "create",
                "--base",
                "main",
                "--head",
                branch_name,
                "--title",
                pr_title,
                "--body",
                full_pr_body,
            ]
            for label in norm_labels:
                pr_cmd.extend(["--label", label])
            pr_res = subprocess.run(pr_cmd, cwd=WORKSPACE_DIR, capture_output=True, text=True)
            if pr_res.returncode != 0:
                if "already exists" in pr_res.stderr.lower():
                    return f"Branch atualizada e commit enviado para o PR existente ({branch_name}). Score de risco: {score} ({risk_label})."
                return f"Erro: Falha ao criar Pull Request via gh para '{branch_name}': {pr_res.stderr.strip()}"
            return f"Pull Request criado com sucesso: {pr_res.stdout.strip()} [Score de risco: {score} ({risk_label})]"
        except Exception as exc:
            return f"Falha na automação Git/PR: {exc}"

    @staticmethod
    def view_issue(issue_number: int) -> str:
        """Lê o conteúdo de uma GitHub Issue ou arquivo local de finding."""
        if LOCAL_TRACKER != "file":
            try:
                res = subprocess.run(
                    ["gh", "issue", "view", str(issue_number)],
                    cwd=WORKSPACE_DIR,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                pass
        local_file = os.path.join(WORKSPACE_DIR, f"agents/findings/issue-{issue_number}.md")
        if os.path.isfile(local_file):
            with open(local_file, encoding="utf-8") as handle:
                return handle.read()
        return f"Issue #{issue_number} não encontrada."

    @staticmethod
    def view_ground_truth(file_path: str = "") -> str:
        """Lê o gabarito (Ground Truth) seguro gerado pelo injetor de caos dentro do workspace."""
        default_gt = "chaos-test/.ground-truth/ground-truth.json"
        target_path = _resolve_workspace_path(file_path or default_gt)
        if not target_path:
            return "Erro: Caminho de ground-truth fora do workspace permitido."
        if not os.path.isfile(target_path):
            return "Erro: Nenhum arquivo de gabarito (ground-truth.json) encontrado. Execute o injetor de caos primeiro."
        try:
            with open(target_path, encoding="utf-8") as handle:
                return handle.read()
        except Exception as exc:
            return f"Erro ao ler ground-truth: {exc}"

    @staticmethod
    def view_pull_request(pr_number: int) -> str:
        """Lê o título, descrição, labels e diff de um Pull Request para auditoria."""
        try:
            res = subprocess.run(
                ["gh", "pr", "view", str(pr_number)],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
                timeout=15,
            )
            diff_res = subprocess.run(
                ["gh", "pr", "diff", str(pr_number)],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = res.stdout.strip()
            if diff_res.returncode == 0 and diff_res.stdout.strip():
                out += f"\n\n--- Diff do PR #{pr_number} ---\n{diff_res.stdout.strip()}"
            return out or f"PR #{pr_number} não retornou dados."
        except Exception as exc:
            return f"Erro ao consultar PR #{pr_number}: {exc}"

    @staticmethod
    def publish_scorecard(issue_number: int, scorecard_markdown: str) -> str:
        """Publica o Chaos Scorecard como comentário na Issue ou arquivo local de auditoria."""
        if LOCAL_TRACKER != "file":
            try:
                res = subprocess.run(
                    ["gh", "issue", "comment", str(issue_number), "--body", scorecard_markdown],
                    cwd=WORKSPACE_DIR,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if res.returncode == 0:
                    return f"Scorecard publicado com sucesso como comentário na Issue #{issue_number}."
            except Exception:
                pass
        out_file = os.path.join(WORKSPACE_DIR, f"agents/findings/scorecard-issue-{issue_number}.md")
        os.makedirs(os.path.dirname(out_file), exist_ok=True)
        with open(out_file, "w", encoding="utf-8") as handle:
            handle.write(scorecard_markdown)
        return f"Scorecard publicado localmente em: {out_file} (Issue #{issue_number})."


TOOLS_SCHEMA = [
    {
        "name": "view_issue",
        "description": "Lê o título, corpo, labels e diagnóstico completo de uma Issue (ex: issue_number=29).",
        "parameters": {"type": "object", "properties": {"issue_number": {"type": "integer"}}, "required": ["issue_number"]},
    },
    {
        "name": "comment_issue",
        "description": "Comenta na Issue sem alterar o repositório Git (use quando o manifesto Git já estiver saudável ou houver apenas drift em runtime).",
        "parameters": {
            "type": "object",
            "properties": {
                "issue_number": {"type": "integer"},
                "body": {"type": "string"},
            },
            "required": ["issue_number", "body"],
        },
    },
    {
        "name": "kubectl_inspect",
        "description": "Executa comandos de leitura no cluster K8s (ex: 'get pods -n apps -o wide', 'describe pod <nome> -n apps', 'logs <nome> -n apps --previous', 'top pod -n apps').",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    },
    {
        "name": "query_prometheus",
        "description": "Consulta métricas na API Prometheus/OpenObserve via PromQL (ex: taxa de 5xx, latência, CPU).",
        "parameters": {"type": "object", "properties": {"promql": {"type": "string"}}, "required": ["promql"]},
    },
    {
        "name": "scrape_pod_metrics",
        "description": "Coleta o /metrics instantâneo do pod via Kubelet Proxy sem depender de banco de métricas.",
        "parameters": {
            "type": "object",
            "properties": {
                "pod_name": {"type": "string"},
                "port": {"type": "integer"},
                "namespace": {"type": "string"},
            },
            "required": ["pod_name"],
        },
    },
    {
        "name": "query_loki_logs",
        "description": "Consulta logs estruturados no Loki com LogQL (ex: '{service_name=\"service-api\"} |= \"error\"').",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "read_file",
        "description": "Lê o conteúdo de um arquivo do repositório (ex: 'apps/service-api/deployment.yaml').",
        "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]},
    },
    {
        "name": "apply_patch",
        "description": "Aplica conteúdo corrigido em um arquivo permitido (dentro de apps/ ou observability/).",
        "parameters": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "new_content": {"type": "string"}},
            "required": ["file_path", "new_content"],
        },
    },
    {
        "name": "create_issue",
        "description": "Abre uma Issue formal de achado de observabilidade com título, diagnóstico e labels.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "body", "labels"],
        },
    },
    {
        "name": "create_git_pr",
        "description": "Cria branch Git, commita o arquivo corrigido e abre um Pull Request (agent-fix).",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_name": {"type": "string"},
                "commit_msg": {"type": "string"},
                "pr_title": {"type": "string"},
                "pr_body": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["branch_name", "commit_msg", "pr_title", "pr_body", "labels"],
        },
    },
    {
        "name": "view_ground_truth",
        "description": "Lê o gabarito oficial e parâmetros da injeção de caos (Ground Truth) para auditoria.",
        "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": []},
    },
    {
        "name": "view_pull_request",
        "description": "Lê detalhes e diff completo de um Pull Request para auditoria de patch.",
        "parameters": {"type": "object", "properties": {"pr_number": {"type": "integer"}}, "required": ["pr_number"]},
    },
    {
        "name": "publish_scorecard",
        "description": "Publica o relatório final de auditoria (Chaos Scorecard) com nota de resiliência e acurácia.",
        "parameters": {
            "type": "object",
            "properties": {"issue_number": {"type": "integer"}, "scorecard_markdown": {"type": "string"}},
            "required": ["issue_number", "scorecard_markdown"],
        },
    },
]


def _parse_positive_int(value: Any, field_name: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    cleaned = str(value).strip().lstrip("#")
    if not cleaned.isdigit() or int(cleaned) <= 0:
        return None
    return int(cleaned)


def execute_tool(name: str, args: dict[str, Any]) -> str:
    """Despacha a chamada para a ferramenta correspondente."""
    if name in ("view_issue", "gh issue view", "gh_issue_view"):
        issue_num = _parse_positive_int(args.get("issue_number") or args.get("issue") or args.get("number"), "issue_number")
        if issue_num is None:
            return "Erro: parâmetro inteiro positivo 'issue_number' é obrigatório para view_issue."
        return ToolRegistry.view_issue(issue_num)
    if name == "comment_issue":
        issue_num = _parse_positive_int(args.get("issue_number") or args.get("issue") or args.get("number"), "issue_number")
        if issue_num is None:
            return "Erro: parâmetro inteiro positivo 'issue_number' é obrigatório para comment_issue."
        return ToolRegistry.comment_issue(issue_num, args.get("body", ""))
    if name == "kubectl_inspect":
        return ToolRegistry.kubectl_inspect(args.get("command", ""))
    if name == "query_prometheus":
        return ToolRegistry.query_prometheus(args.get("promql", ""))
    if name == "scrape_pod_metrics":
        return ToolRegistry.scrape_pod_metrics(
            args.get("pod_name", ""),
            args.get("port", 8000),
            args.get("namespace", "apps"),
        )
    if name == "query_loki_logs":
        return ToolRegistry.query_loki_logs(args.get("query", ""), args.get("limit", 50))
    if name == "read_file":
        return ToolRegistry.read_file(args.get("file_path", ""))
    if name == "apply_patch":
        return ToolRegistry.apply_patch(args.get("file_path", ""), args.get("new_content", ""))
    if name == "create_issue":
        return ToolRegistry.create_issue(args.get("title", ""), args.get("body", ""), args.get("labels", []))
    if name == "create_git_pr":
        return ToolRegistry.create_git_pr(
            args.get("branch_name", ""),
            args.get("commit_msg", ""),
            args.get("pr_title", ""),
            args.get("pr_body", ""),
            args.get("labels", []),
        )
    if name == "view_ground_truth":
        return ToolRegistry.view_ground_truth(args.get("file_path", ""))
    if name == "view_pull_request":
        pr_num = _parse_positive_int(args.get("pr_number") or args.get("pr") or args.get("number"), "pr_number")
        if pr_num is None:
            return "Erro: parâmetro inteiro positivo 'pr_number' é obrigatório para view_pull_request."
        return ToolRegistry.view_pull_request(pr_num)
    if name == "publish_scorecard":
        issue_num = _parse_positive_int(args.get("issue_number") or args.get("issue"), "issue_number")
        if issue_num is None:
            return "Erro: parâmetro inteiro positivo 'issue_number' é obrigatório para publish_scorecard."
        return ToolRegistry.publish_scorecard(issue_num, args.get("scorecard_markdown", ""))
    return f"Ferramenta desconhecida: {name}"


def call_ollama(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Chama a API OpenAI-compatível do Ollama local via urllib."""
    if AI_PROVIDER != "ollama":
        raise RuntimeError(
            f"Provedor '{AI_PROVIDER}' não suportado pelo agent_runner.py. "
            "Este motor opera exclusivamente com AIOPS_AI_PROVIDER=ollama."
        )

    url = f"{OLLAMA_HOST}/v1/chat/completions"
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "temperature": 0.1,
        "stream": False,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Falha na API do Ollama ({resp.status}): {resp.read().decode('utf-8')}")
            parsed = json.loads(resp.read().decode("utf-8"))
            if not isinstance(parsed, dict):
                raise RuntimeError("Resposta inesperada da API do Ollama (esperado objeto JSON).")
            return parsed
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Não foi possível conectar ao Ollama em {OLLAMA_HOST}. "
            "Verifique se o container está rodando ('make local-aiops-ollama-up'). "
            f"Detalhe: {exc}"
        ) from exc


def run_agent_loop(role: str, system_prompt: str, user_instruction: str, max_turns: int = 10) -> tuple[bool, str]:
    """Executa o loop ReAct do agente interagindo com o modelo local no Ollama."""
    role_tool_names = {
        "log-analyzer": ["kubectl_inspect", "query_prometheus", "scrape_pod_metrics", "query_loki_logs", "create_issue"],
        "pr-creator": ["view_issue", "read_file", "apply_patch", "create_git_pr", "comment_issue"],
        "evaluator": ["view_ground_truth", "view_issue", "view_pull_request", "read_file", "publish_scorecard"],
    }.get(role, [t["name"] for t in TOOLS_SCHEMA])

    active_tools = [t for t in TOOLS_SCHEMA if t["name"] in role_tool_names]

    tools_prompt = f"""
Você tem acesso às seguintes ferramentas técnicas de infraestrutura e observabilidade:
{json.dumps(active_tools, indent=2, ensure_ascii=False)}

Para executar uma ferramenta técnica, responda com um bloco JSON EXATAMENTE neste formato:
```json
{{
  "tool": "nome_da_ferramenta",
  "arguments": {{ "param1": "valor" }}
}}
```
Importante: execute primeiro as ferramentas de inspeção necessárias para diagnosticar a causa-raiz com dados reais. Ao concluir, chame 'create_issue' (log-analyzer), 'create_git_pr' ou 'comment_issue' (pr-creator), ou 'publish_scorecard' (evaluator).
"""
    messages = [
        {"role": "system", "content": system_prompt + "\n\n" + tools_prompt},
        {"role": "user", "content": user_instruction},
    ]

    print(f"🤖 Iniciando Agente AIOps [{role} | Modelo: {OLLAMA_MODEL} via {AI_PROVIDER}]...")
    tool_call_history: list[str] = []

    for turn in range(1, max_turns + 1):
        print(f"\n--- [Turno {turn}/{max_turns}] Consultando Modelo ---")
        response = call_ollama(messages)
        content = str(response["choices"][0]["message"]["content"])
        messages.append({"role": "assistant", "content": content})
        print(f"Resposta do Modelo:\n{content}\n")

        tool_call = _extract_tool_call(content)
        if not tool_call:
            print("✅ Agente finalizou a execução.")
            return True, content

        tool_name = str(tool_call.get("tool", ""))
        tool_args = tool_call.get("arguments", {})
        if not isinstance(tool_args, dict):
            tool_args = {}

        if tool_name not in role_tool_names:
            obs = f"Erro: Ferramenta '{tool_name}' não está autorizada para o papel '{role}'."
        else:
            print(f"⚡ Executando ferramenta: {tool_name} com {tool_args}")
            obs = execute_tool(tool_name, tool_args)
            print(f"📊 Observação retornada ({len(obs)} caracteres):\n{obs[:400]}...")

        # Ações terminais: encerram o ciclo apenas se concluídas com sucesso real
        if tool_name == "create_issue" and "Issue" in obs and "Falha" not in obs and "Erro" not in obs:
            print(f"🎯 Ação terminal '{tool_name}' concluída com sucesso! Encerrando ciclo do agente.")
            return True, obs
        if tool_name == "create_git_pr" and ("Pull Request criado" in obs or "Branch" in obs) and "Falha" not in obs and "Erro" not in obs:
            print(f"🎯 Ação terminal '{tool_name}' concluída com sucesso! Encerrando ciclo do agente.")
            return True, obs
        if tool_name == "comment_issue" and "Comentário registrado" in obs and "Erro" not in obs:
            print(f"🎯 Ação terminal '{tool_name}' concluída com sucesso! Encerrando ciclo do agente.")
            return True, obs
        if tool_name == "publish_scorecard" and "Scorecard" in obs and "Falha" not in obs and "Erro" not in obs:
            print(f"🎯 Ação terminal '{tool_name}' concluída com sucesso! Encerrando ciclo do agente.")
            return True, obs

        # Prevenção de loops e orientação de progresso para modelos menores
        tool_call_sig = f"{tool_name}:{json.dumps(tool_args, sort_keys=True)}"
        if tool_call_history.count(tool_call_sig) >= 1:
            if role == "log-analyzer":
                obs += (
                    "\n\n⚠️ ATENÇÃO: Você repetiu a mesma chamada de ferramenta anterior. "
                    "Você já possui evidências suficientes. Formule agora sua conclusão e chame "
                    "'create_issue' com title, body detalhado (RCA) e labels."
                )
            elif role == "pr-creator":
                obs += (
                    "\n\n⚠️ ATENÇÃO: Chamada repetida. Se houver correção real no manifesto Git, "
                    "use 'apply_patch' e 'create_git_pr'. Se o manifesto Git já estiver saudável, "
                    "use 'comment_issue' explicando o diagnóstico."
                )
        elif role == "log-analyzer" and turn >= 3:
            obs += (
                "\n\n[ORIENTAÇÃO]: Dados de diagnóstico e inspeção foram coletados com sucesso. "
                "Prossiga para abrir a Issue de achado chamando a ferramenta 'create_issue' "
                "(com title, body contendo RCA e labels)."
            )
        tool_call_history.append(tool_call_sig)

        messages.append({"role": "user", "content": f"Observation from {tool_name}:\n{obs}"})

    print("❌ Limite de turnos atingido sem concluir a ação terminal.", file=sys.stderr)
    return False, "Atingido limite de turnos de execução."


def main() -> None:
    parser = argparse.ArgumentParser(description="AIOps Agent Runner")
    parser.add_argument("--role", choices=["log-analyzer", "pr-creator", "evaluator"], required=True, help="Papel do agente")
    parser.add_argument("--task-file", help="Caminho para o TASK.md")
    parser.add_argument("--context", default="", help="Contexto operacional (sinais ou número da issue)")
    parser.add_argument("--app", default="", help="Foco em um microsserviço específico (opcional)")
    parser.add_argument("--hint", default="", help="Pista, contexto ou hipótese do operador humano (opcional)")
    parser.add_argument("--force", action="store_true", help="Força investigação ignorando pre-check de métricas")
    args = parser.parse_args()

    task_content = ""
    if args.task_file and os.path.exists(args.task_file):
        with open(args.task_file, encoding="utf-8") as handle:
            task_content = handle.read()

    enriched_context = args.context
    if args.app:
        enriched_context += f" | Foco investigativo direcionado ao componente: '{args.app}'"
    if args.hint:
        enriched_context += f" | Pista fornecida pelo operador humano: '{args.hint}'"
    if args.force:
        enriched_context += " | Modo: Forçado manualmente por operador (Modo Laboratório/Treinamento)"

    system_prompt = f"Você é o Agente de AIOps ({args.role}).\n{task_content}"
    if args.role == "log-analyzer":
        user_instruction = (
            f"Inicie a execução da sua tarefa investigando o cluster.\n"
            f"Contexto informado: {enriched_context}\n"
            "OBRIGATÓRIO: Responda imediatamente chamando uma ferramenta técnica em JSON "
            "(ex: 'kubectl_inspect' com 'get pods -n apps -o wide') para inspecionar os pods e métricas antes de tirar conclusões."
        )
    elif args.role == "pr-creator":
        user_instruction = (
            f"Inicie a execução da sua tarefa para avaliar e propor a correção (PR).\n"
            f"Contexto informado: {enriched_context}\n"
            "OBRIGATÓRIO: Siga rigorosamente este fluxo passo a passo:\n"
            "Passo 1: Chame 'view_issue' para ler o diagnóstico completo da issue e identificar o app e a categoria de sinal.\n"
            "Passo 2: Chame 'read_file' no manifesto relevante dentro de apps/ ou observability/.\n"
            "Passo 3: Compare o defeito relatado com o conteúdo real no Git. "
            "Se o arquivo no Git JÁ estiver saudável (ex: falha injetada apenas em runtime / drift) ou não houver correção segura, "
            "NÃO altere o arquivo e chame 'comment_issue' explicando o achado.\n"
            "Passo 4: Somente se houver defeito real no manifesto Git, chame 'apply_patch' e depois 'create_git_pr' "
            "com branch_name, commit_msg, pr_title, pr_body e labels ['agent-fix', 'signal:<categoria>', 'app:<nome-do-app>'].\n"
            "Inicie agora executando o Passo 1 com 'view_issue'."
        )
    elif args.role == "evaluator":
        user_instruction = (
            f"Inicie a execução da sua tarefa como Agente Avaliador Autônomo (Evaluator Agent).\n"
            f"Contexto informado: {enriched_context}\n"
            "OBRIGATÓRIO: Siga rigorosamente este fluxo passo a passo:\n"
            "Passo 1: Chame 'view_ground_truth' para ler o gabarito oficial da injeção de caos.\n"
            "Passo 2: Chame 'view_issue' para ler o diagnóstico reportado pelo log-analyzer.\n"
            "Passo 3: Opcionalmente chame 'view_pull_request' para avaliar a qualidade e o raio de explosão do patch proposto.\n"
            "Passo 4: Compare a causa-raiz identificada com o gabarito oficial e calcule a Acurácia de Causa-Raiz (RCA Accuracy: 0-100%).\n"
            "Passo 5: Formate o relatório Markdown do Chaos Scorecard e chame 'publish_scorecard' com a nota final de resiliência.\n"
            "Inicie agora executando o Passo 1 com 'view_ground_truth'."
        )
    else:
        user_instruction = f"Inicie a execução da sua tarefa de forma autônoma.\nContexto informado: {enriched_context}"

    ok, _ = run_agent_loop(args.role, system_prompt, user_instruction)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
