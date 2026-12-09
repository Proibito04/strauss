#!/usr/bin/env python3
"""Локальный stdio-мост MCP для контролируемой передачи задач кодовым CLI."""
from collections import deque
import concurrent.futures
import contextlib
import copy
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

if __package__:
    from . import isolated_git, isolated_worker, task_archive, task_cleanup, task_git, task_service, task_store
else:
    import isolated_git
    import isolated_worker
    import task_archive
    import task_cleanup
    import task_git
    import task_service
    import task_store

HOME = os.path.realpath(os.path.expanduser("~"))
MAX_TASK = 20000
MAX_OUTPUT = 18000
MAX_RAW_OUTPUT = 2 * 1024 * 1024
DELEGATE_TIMEOUT = 7200
CONSULT_TIMEOUT = 7200
SHUTDOWN_GRACE_SECONDS = 5.0
MAX_CONSULTANTS = 3
DEFAULT_MAX_SESSION_CALLS = 4
DEFAULT_MAX_SESSION_PEERS = 3
MAX_SESSION_AGENT_CALLS = DEFAULT_MAX_SESSION_CALLS
MAX_SESSION_PEERS = DEFAULT_MAX_SESSION_PEERS
ACTIVE_CHILD_GROUPS = set()
ACTIVE_CHILDREN_BY_REQUEST = {}
MCP_REQUESTS = {}
MCP_STATE_LOCK = threading.RLock()
MCP_STDOUT_LOCK = threading.Lock()

DEFAULT_AGENTS = {
    "codex": {
        "env": "CODEX_BIN", "command": "codex", "label": "Codex CLI",
        "model_args": ["--model", "{model}"],
        "args": {
            "research": ["exec", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "--json"],
            "implement": ["exec", "--ephemeral", "--sandbox", "workspace-write", "--skip-git-repo-check", "--json"],
        },
        "task_args": {"research": ["--", "{task}"], "implement": ["--", "{task}"]},
    },
    "agy": {
        "env": "AGY_BIN", "command": "agy", "label": "Antigravity CLI",
        "model_args": ["--model", "{model}"],
        "args": {
            "research": ["--mode", "plan", "--output-format", "json"],
            "implement": ["--mode", "accept-edits", "--output-format", "json"],
        },
        "task_args": {"research": ["--print={task}"], "implement": ["--print={task}"]},
    },
    "claude": {
        "env": "CLAUDE_BIN", "command": "claude", "label": "Claude Code",
        "model_args": ["--model", "{model}"],
        "args": {
            "research": ["--permission-mode", "plan", "--print", "--output-format", "json"],
            "implement": ["--print", "--output-format", "json"],
        },
        "task_args": {"research": ["--", "{task}"], "implement": ["--", "{task}"]},
    },
    "opencode": {
        "env": "OPENCODE_BIN", "command": "opencode", "label": "OpenCode",
        "model_args": ["--model", "{model}"],
        "args": {
            # The shared OpenCode server can keep the project root from the
            # lead session and ignore subprocess cwd. A private server makes
            # each delegated call honor its isolated worktree.
            "research": ["run", "--standalone", "--format", "json", "--agent", "plan"],
            "implement": ["run", "--standalone", "--format", "json", "--agent", "build"],
        },
        "task_args": {"research": ["--", "{task}"], "implement": ["--", "{task}"]},
    },
}

CONFIG_ROOT = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
CONFIG_PATH = os.path.join(CONFIG_ROOT, "agent-orchestrator", "config.json")
DATA_ROOT = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share")
USAGE_DB = os.path.join(DATA_ROOT, "agent-orchestrator", "usage.sqlite3")

def load_config(path=CONFIG_PATH, execution=None):
    """Загружает настройки пользователей, не требуя их для штатного запуска."""
    settings = {
        "agents": {},
        "profiles": {"native": {"description": "Use each CLI's configured default model", "models": {}}},
        "default_profile": "native",
        "max_session_calls": DEFAULT_MAX_SESSION_CALLS,
        "max_session_peers": DEFAULT_MAX_SESSION_PEERS,
    }
    user_settings = {}
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as source:
            user_settings = json.load(source)
        if not isinstance(user_settings, dict):
            raise ValueError("{} must contain a JSON object".format(path))
        if not isinstance(user_settings.get("agents", {}), dict):
            raise ValueError("config 'agents' must be an object")
        if not isinstance(user_settings.get("profiles", {}), dict):
            raise ValueError("config 'profiles' must be an object")
        settings["agents"].update(user_settings.get("agents", {}))
        settings["profiles"].update(user_settings.get("profiles", {}))
        settings["default_profile"] = user_settings.get("default_profile", "native")
        if "max_task_calls" in user_settings:
            settings["max_session_calls"] = user_settings["max_task_calls"]
        elif "max_session_calls" in user_settings:
            settings["max_session_calls"] = user_settings["max_session_calls"]
        if "max_task_peers" in user_settings:
            settings["max_session_peers"] = user_settings["max_task_peers"]
        elif "max_session_peers" in user_settings:
            settings["max_session_peers"] = user_settings["max_session_peers"]

    for limit_key in ("max_session_calls", "max_session_peers"):
        limit_val = settings[limit_key]
        if not isinstance(limit_val, int) or isinstance(limit_val, bool) or limit_val < 1:
            raise ValueError("config {!r} must be a positive integer".format(limit_key))

    agents = copy.deepcopy(DEFAULT_AGENTS)
    for name, override in settings["agents"].items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
            raise ValueError("invalid agent name {!r}; use lowercase letters, numbers, '_' or '-'".format(name))
        if not isinstance(override, dict):
            raise ValueError("agent {!r} settings must be an object".format(name))
        if override.get("enabled", True) is False:
            agents.pop(name, None)
            continue
        spec = copy.deepcopy(agents.get(name, {}))
        for key, value in override.items():
            if key == "enabled":
                continue
            if key in ("args", "task_args") and isinstance(value, dict):
                spec.setdefault(key, {}).update(value)
            else:
                spec[key] = value
        for key in ("command", "label", "args", "task_args"):
            if key not in spec:
                raise ValueError("agent {!r} needs {!r} in config".format(name, key))
        if not isinstance(spec["command"], str) or not spec["command"].strip():
            raise ValueError("agent {!r} command must be a non-empty string".format(name))
        if "env" in spec and not isinstance(spec["env"], str):
            raise ValueError("agent {!r} env must be a string".format(name))
        for mode in ("research", "implement"):
            if (not isinstance(spec["args"].get(mode), list)
                    or not all(isinstance(value, str) for value in spec["args"][mode])
                    or not isinstance(spec["task_args"].get(mode), list)
                    or not all(isinstance(value, str) for value in spec["task_args"][mode])):
                raise ValueError("agent {!r} needs args and task_args for {} mode".format(name, mode))
        if "preferred_model" in spec and not isinstance(spec["preferred_model"], str):
            raise ValueError("agent {!r} preferred_model must be a string".format(name))
        preferred_models = spec.get("preferred_models", {})
        if not isinstance(preferred_models, dict) or set(preferred_models) - {"research", "implement"}:
            raise ValueError("agent {!r} preferred_models may contain research and implement only".format(name))
        if any(not isinstance(model, str) for model in preferred_models.values()):
            raise ValueError("agent {!r} preferred_models must contain strings".format(name))
        if "model_args" in spec and (not isinstance(spec["model_args"], list)
                                     or not all(isinstance(value, str) for value in spec["model_args"])):
            raise ValueError("agent {!r} model_args must be a list of strings".format(name))
        if (spec.get("preferred_model") or any(preferred_models.values())) and not spec.get("model_args"):
            raise ValueError("agent {!r} needs model_args to use preferred models".format(name))
        if not isinstance(spec["label"], str):
            raise ValueError("agent {!r} label must be a string".format(name))
        if "parser" in spec and spec["parser"] not in ("codex", "claude", "agy", "opencode", "plain"):
            raise ValueError("agent {!r} parser must be one of codex, claude, agy, opencode, plain".format(name))
        agents[name] = spec

    profiles = settings["profiles"]
    if not profiles or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) for name in profiles):
        raise ValueError("profile names must use lowercase letters, numbers, '_' or '-'")
    for name, profile in profiles.items():
        if not isinstance(profile, dict) or not isinstance(profile.get("models", {}), dict):
            raise ValueError("profile {!r} must contain a models object".format(name))
        unknown = set(profile.get("models", {})) - set(agents)
        if unknown:
            raise ValueError("profile {!r} refers to unknown agents: {}".format(name, ", ".join(sorted(unknown))))
        if any(not isinstance(model, str) for model in profile.get("models", {}).values()):
            raise ValueError("profile {!r} model names must be strings".format(name))
        for agent, model in profile.get("models", {}).items():
            if model and not agents[agent].get("model_args"):
                raise ValueError("agent {!r} needs model_args to use a profile model".format(agent))
    if settings["default_profile"] not in profiles:
        raise ValueError("default_profile must name a profile in config")
    options = user_settings.get("execution", {})
    if not isinstance(options, dict):
        raise ValueError("config 'execution' must be an object")
    defaults = {"timeout_seconds": DELEGATE_TIMEOUT, "max_workers": 4, "max_corrections": 3,
                "worktree_root": os.path.join(HOME, ".agent-orchestrator", "worktrees"),
                "claude_worker_image": None}
    if set(options) - defaults.keys():
        raise ValueError("unknown execution setting")
    options = defaults | options
    for key, low, high in (("timeout_seconds", 1, 86400), ("max_workers", 1, 64), ("max_corrections", 0, 100)):
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}")
    image = options["claude_worker_image"]
    if image is not None and (not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)):
        raise ValueError("execution.claude_worker_image must be a local SHA-256 Docker image ID")
    root = options["worktree_root"]
    if not isinstance(root, str) or not os.path.isabs(os.path.expanduser(root)):
        raise ValueError("worktree_root must be an absolute path")
    options["worktree_root"] = os.path.realpath(os.path.expanduser(root))
    if execution is not None:
        execution.update(options)
    return agents, profiles, settings["default_profile"], settings["max_session_calls"], settings["max_session_peers"]


def load_settings(path=CONFIG_PATH):
    """Возвращает каталог агентов, профили и профиль по умолчанию."""
    return load_config(path)[:3]


EXECUTION = {}
AGENTS, PROFILES, DEFAULT_PROFILE, MAX_SESSION_AGENT_CALLS, MAX_SESSION_PEERS = load_config(execution=EXECUTION)

# The host that loaded this MCP server is the orchestrator. Excluding it avoids
# recursive calls while leaving every other installed CLI available.
ORCHESTRATOR = os.environ.get("AGENT_ORCHESTRATOR_HOST", "generic").strip().lower() or "generic"

def available_agents():
    return {name: spec for name, spec in AGENTS.items() if name != ORCHESTRATOR}

def resolve_task_id(value=None):
    if value is None or value == "":
        return "task-{}-{}".format(time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), uuid.uuid4().hex[:8])
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise ValueError("task_id must be 1-128 letters, numbers, dots, underscores, colons, or hyphens")
    return value

def required_task_id(args):
    """Requires a stable task ID so repeated agent runs share one hard budget."""
    if not isinstance(args, dict) or not isinstance(args.get("task_id"), str) or not args["task_id"].strip():
        raise ValueError("task_id is required for agent calls; reuse the same value across one task")
    return resolve_task_id(args["task_id"])

def required_session_id(args):
    """Requires the stable caller-supplied identifier for the current chat."""
    if not isinstance(args, dict) or not isinstance(args.get("session_id"), str) or not args["session_id"].strip():
        raise ValueError("session_id is required; create one identifier for this chat and reuse it for all agent calls")
    return resolve_task_id(args["session_id"])

def open_db(path=None):
    """Открывает SQLite-соединение с гарантированным закрытием после выхода из контекста."""
    path = path or USAGE_DB
    task_store.ensure_schema(path)
    return contextlib.closing(sqlite3.connect(path, timeout=10))


def reserve_in_database(database, task_id, agents):
    """Charge the legacy per-task quota inside the caller's write transaction."""
    row = database.execute("SELECT calls_reserved, agents_json FROM task_agent_budgets WHERE task_id = ?",
                           (task_id,)).fetchone()
    if row:
        calls_reserved, agent_names = row[0], set(json.loads(row[1]))
    else:
        calls_reserved, agent_names = 0, set()
    requested_agents = set(agents)
    if calls_reserved + len(agents) > MAX_SESSION_AGENT_CALLS:
        raise ValueError("task {!r} has used {}/{} agent calls; this request needs {} more. No agents were started.".format(
            task_id, calls_reserved, MAX_SESSION_AGENT_CALLS, len(agents)))
    combined_agents = agent_names | requested_agents
    if len(combined_agents) > MAX_SESSION_PEERS:
        raise ValueError("task {!r} already involves {} distinct peer agents; the limit is {}. No agents were started.".format(
            task_id, len(agent_names), MAX_SESSION_PEERS))
    database.execute("""INSERT INTO task_agent_budgets(task_id, calls_reserved, agents_json) VALUES (?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET calls_reserved=excluded.calls_reserved, agents_json=excluded.agents_json""",
        (task_id, calls_reserved + len(agents), json.dumps(sorted(combined_agents))))


def reserve_agent_calls(task_id, agents, path=None):
    with open_db(path) as database, database:
        database.execute("BEGIN IMMEDIATE")
        reserve_in_database(database, task_id, agents)


def store_usage(task_id, agent, model, mode, exit_code, timed_out, duration, usage, path=None):
    """Сохраняет только метаданные вызова и сообщённые CLI счётчики; текст задачи не сохраняется."""
    path = path or USAGE_DB
    values = usage or {}
    with open_db(path) as database, database:
        database.execute("""INSERT INTO agent_calls (
            task_id, agent, model, mode, created_at, exit_code, timed_out, duration_seconds,
            usage_reported, input_tokens, output_tokens, cached_input_tokens,
            cache_write_tokens, reasoning_tokens, total_tokens
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
            task_id, agent, model, mode, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            int(exit_code), int(timed_out), round(duration, 3), int(bool(usage)),
            values.get("input_tokens"), values.get("output_tokens"),
            values.get("cached_input_tokens"), values.get("cache_write_tokens"),
            values.get("reasoning_tokens"), values.get("total_tokens"),
        ))


def agent_binary(agent):
    """Находит CLI по переопределению или в текущем PATH."""
    spec = AGENTS[agent]
    env_name = spec.get("env", "AGENT_ORCHESTRATOR_BIN_" + agent.upper().replace("-", "_"))
    binary = os.environ.get(env_name) or (spec["command"] if os.path.isfile(spec["command"]) else shutil.which(spec["command"]))
    if not binary or not os.path.isfile(binary):
        raise RuntimeError("{} CLI not found; install it or set {}".format(agent, env_name))
    return binary

def agent_model(agent, profile=None, mode=None):
    profile = profile or DEFAULT_PROFILE
    if profile not in PROFILES:
        raise ValueError("unknown model profile: {}".format(profile))
    return (PROFILES[profile].get("models", {}).get(agent)
            or AGENTS[agent].get("preferred_models", {}).get(mode, "")
            or AGENTS[agent].get("preferred_model", ""))

def profile_schema():
    return {"type": "string", "enum": sorted(PROFILES), "default": DEFAULT_PROFILE,
            "description": "Model profile; omitted means {}.".format(DEFAULT_PROFILE)}

def tool(name, description, properties, required):
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": required}}

def session_limit_phrase():
    if (MAX_SESSION_AGENT_CALLS, MAX_SESSION_PEERS) == (DEFAULT_MAX_SESSION_CALLS, DEFAULT_MAX_SESSION_PEERS):
        return "четыре запуска агента и не более трёх разных помощников"
    return "{} запусков агента и не более {} разных помощников".format(MAX_SESSION_AGENT_CALLS, MAX_SESSION_PEERS)


def tools_for_host():
    agents = available_agents()
    names = list(agents)
    profile = profile_schema()
    limit_phrase = session_limit_phrase()
    tools = [
        tool("agent_catalog", "Show available coding agents, preferred models, and model profiles.", {}, []),
        tool("usage_report", "Read local CLI counters grouped by task, agent and requested model. Budgets are per task.",
             {"task_id": {"type": "string", "description": "Optional task group identifier; omitted lists recent task groups."},
              "session_id": {"type": "string", "description": "Legacy caller chat identifier."},
              "offset": {"type": "integer", "minimum": 0, "description": "Offset within recent tasks or calls for one task."},
              "group_offset": {"type": "integer", "minimum": 0, "description": "Model group offset for one task."},
              "agent": {"type": "string"}, "model": {"type": "string"}, "repository": {"type": "string"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}, []),
    ]
    if len(names) >= 2:
        tools.append(tool(
            "consult_agents",
            "Используй экономно: обычно достаточно одного исполнителя, а ведущий сам проверяет изменения и проверки. Запускай двух или трёх агентов параллельно, только если независимые мнения могут изменить важное или неопределённое решение; это заменяет отдельный исследовательский вызов. Жёсткий лимит на одну задачу (task_id) общий с delegate_agent: {}. Повторяй один task_id в рамках одной задачи и создавай новый task_id для следующей задачи в чате; session_id используется для идентификации чата. Превышение лимита отклоняется до запуска агентов. Не повторяй вызов без сбоя или конкретного замечания.".format(limit_phrase),
            {"agents": {"type": "array", "items": {"type": "string", "enum": names}, "minItems": 2, "maxItems": min(MAX_CONSULTANTS, len(names))}, "task": {"type": "string"}, "cwd": {"type": "string"}, "profile": profile, "task_id": {"type": "string", "description": "Обязательный постоянный идентификатор одной задачи. Лимит на задачу: {}.".format(limit_phrase)}, "session_id": {"type": "string", "description": "Обязательный идентификатор чата."}},
            ["agents", "task", "cwd", "task_id", "session_id"]))
    if names:
        tools.append(tool(
            "delegate_agent",
            "Передай одному агенту ограниченную задачу. Ведущий сам проверяет изменения и запускает "
            "проверки; повторяй вызов лишь после сбоя или конкретного замечания. Общий лимит на task_id: {}. "
            "Implementation queues durable work and returns its task ID immediately. Poll task_status, "
            "inspect get_diff at awaiting_review and use resume_agent for Claude corrections.".format(limit_phrase),
            {"agent": {"type": "string", "enum": names}, "task": {"type": "string", "maxLength": MAX_TASK},
             "cwd": {"type": "string"}, "mode": {"type": "string", "enum": ["research", "implement"]},
             "profile": profile, "task_id": {"type": "string", "description": "Stable ID for this task."},
             "session_id": {"type": "string", "description": "Caller-supplied chat ID."},
             "title": {"type": "string", "maxLength": 200}, "parent_task_id": {"type": "string"},
             "dependencies": {"type": "array", "maxItems": 32, "items": {"type": "string"},
                              "description": "Existing tasks that must reach approved or integrated before launch."}},
            ["agent", "task", "cwd", "mode", "task_id", "session_id"]))
    task = {"task_id": {"type": "string"}}
    page = {"offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}}
    tools.extend([
        tool("list_tasks", "List saved implementation tasks, newest update first.",
             {**page, "status": {"type": "string", "enum": [*task_store.STATUSES, "waiting"],
                                 "description": "Use waiting for queued initial tasks and queued corrections."},
              "repository": {"type": "string"}}, []),
        tool("task_status", "Read task state, identifiers, workspace and execution metadata.", task, ["task_id"]),
        tool("task_result", "Read the task description and latest bounded worker result.", task, ["task_id"]),
        tool("get_logs", "Page through task transitions, worker activity and bounded completed-attempt output.",
             {**task, **page}, ["task_id"]),
        tool("get_diff", "Review tracked and new files against the pinned base. Page through the diff and changed filenames.",
             {**task, "offset": page["offset"], "limit": {"type": "integer", "minimum": 1, "maximum": 18000},
              "file_offset": page["offset"], "file_limit": page["limit"]}, ["task_id"]),
        tool("approve_task", "Approve a verified Git snapshot using the review_id returned by get_diff.",
             {**task, "review_id": {"type": "string"}}, ["task_id", "review_id"]),
        tool("integrate_task", "Explicitly integrate the approved working tree into an existing local branch. "
             "Pass the branch's full current commit ID. A conflict preserves both worktrees.",
             {**task, "review_id": {"type": "string"}, "target_branch": {"type": "string"},
              "expected_head": {"type": "string", "description": "Full commit ID of the intended target branch."}},
             ["task_id", "review_id", "target_branch", "expected_head"]),
        tool("cleanup_task", "Explicitly remove the assigned worktree after integration, preserving the task "
             "branch and recorded results. Requires its approved review ID.",
             {**task, "review_id": {"type": "string"}}, ["task_id", "review_id"]),
        tool("recover_task", "Confirm a worker has stopped to reconcile an interrupted running task. For a failed "
             "isolated Claude task, set complete_pending_transfer to recover its preserved Git transfer for manual review.",
             {**task, "worker_stopped": {"type": "boolean"},
              "complete_pending_transfer": {"type": "boolean"}}, ["task_id", "worker_stopped"]),
        tool("cancel_task", "Cancel queued work or request termination of a running worker from any chat.", task, ["task_id"]),
    ])
    if "claude" in agents:
        tools.append(tool("resume_agent", "Queue a correction in the same Claude session and worktree. Poll task_status for its result.",
                          {**task, "feedback": {"type": "string", "maxLength": MAX_TASK}}, ["task_id", "feedback"]))
    return tools

TOOLS = tools_for_host()

def rpc_error(msg_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    write_packet({"jsonrpc": "2.0", "id": msg_id, "error": err})

def write_packet(packet):
    with MCP_STDOUT_LOCK:
        sys.stdout.write(json.dumps(packet, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def result(msg_id, value):
    write_packet({"jsonrpc": "2.0", "id": msg_id, "result": value})

def text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def json_result(value, is_error=False, readable=None):
    response = text_result(readable if readable is not None else json.dumps(value, ensure_ascii=False), is_error)
    response["structuredContent"] = value
    return response

def validate_args(args, task_required=True):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    task = args.get("task", "")
    if task_required and (not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK):
        raise ValueError("task must be a non-empty string of at most 20,000 characters")
    raw_path = args.get("cwd")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("cwd must be a non-empty path")
    path = os.path.realpath(os.path.expanduser(raw_path))
    if path != HOME and not path.startswith(HOME + os.sep):
        raise ValueError("cwd must be inside the home folder")
    if not os.path.isdir(path):
        raise ValueError("cwd must be an existing folder")
    return task, path

def cli_command(agent, task, mode, profile=None, *, resume_session_id=None, model_override=None):
    if agent not in available_agents():
        raise ValueError("unknown agent: {}".format(agent))
    if mode not in ("research", "implement"):
        raise ValueError("unknown mode: {}".format(mode))
    binary = agent_binary(agent)
    spec = AGENTS[agent]
    model = agent_model(agent, profile, mode) if model_override is None else model_override
    def expand(parts):
        fields = {"task": task, "model": model, "agent": agent, "mode": mode}
        return [re.sub(r"\{(task|model|agent|mode)\}", lambda m: fields[m[1]], part)
                for part in parts]
    args = [binary] + expand(spec["args"][mode])
    if model and spec.get("model_args"):
        args.extend(expand(spec["model_args"]))
    if resume_session_id is not None:
        if agent_parser(agent) != "claude" or mode != "implement":
            raise ValueError("Only Claude implementation sessions support resumption.")
        args.extend(["--resume", claude_uuid(resume_session_id)])
    args.extend(expand(spec["task_args"][mode]))
    return args


def claude_uuid(value):
    if isinstance(value, str) and len(value) == 36:
        try:
            canonical = str(uuid.UUID(value))
        except ValueError:
            pass
        else:
            if canonical == value.lower():
                return canonical
    raise ValueError("Claude session_id must be a UUID.")


_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.DOTALL)
_CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-(?:[a-z0-9_-]{12,})|gh[pousr]_[a-z0-9_]{12,}|github_pat_[a-z0-9_]{12,}|"
    r"xox[baprs]-[a-z0-9-]{10,}|AKIA[A-Z0-9]{16})\b")
_AUTH_HEADER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)(\b(?:[a-z0-9_.-]{1,100}[_-])?(?:api[_-]?key|token|secret|password|passwd|"""
    r"""access[_-]?key|private[_-]?key|client[_-]?secret)["']?\s*[:=]\s*)"""
    r"""(?:\[REDACTED\]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&#}\]]+)""")


def redact_text(value):
    """Mask common credential formats before clipping or persisting local text."""
    value = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", value)
    value = _AUTH_HEADER.sub(r"\1 [REDACTED]", value)
    value = _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", value)
    return _CREDENTIAL.sub("[REDACTED]", value)

def json_events(output):
    """Извлекает завершённые структурированные ответы из потока CLI."""
    if output.lstrip().startswith("{"):
        try:
            value = json.loads(output)
        except ValueError:
            pass
        else:
            return [value] if isinstance(value, dict) else []
    events = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events

def normalized_usage(value):
    """Приводит известные названия полей разных CLI к общей форме."""
    if not isinstance(value, dict):
        return None
    aliases = {
        "input_tokens": ("input_tokens", "total_input_tokens", "input"),
        "output_tokens": ("output_tokens", "total_output_tokens", "output"),
        "cached_input_tokens": ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens"),
        "cache_write_tokens": ("cache_creation_input_tokens", "cache_write_tokens"),
        "reasoning_tokens": ("reasoning_output_tokens", "thinking_tokens", "reasoning"),
        "total_tokens": ("total_tokens", "total"),
    }
    normalized = {}
    for target, names in aliases.items():
        for name in names:
            candidate = value.get(name)
            if type(candidate) in (int, float) and 0 <= candidate < 2**63:
                normalized[target] = int(candidate)
                break
    cache = value.get("cache")
    if isinstance(cache, dict):
        for key, target in (("read", "cached_input_tokens"), ("write", "cache_write_tokens")):
            candidate = cache.get(key)
            if type(candidate) in (int, float) and 0 <= candidate < 2**63:
                normalized[target] = int(candidate)
    return normalized or None

def agent_parser(agent):
    return AGENTS.get(agent, {}).get("parser", agent)


def claude_failed(event):
    return bool(event.get("is_error") or str(event.get("subtype", "")).startswith("error"))


def managed_claude_result(code, raw, diagnostics, metadata, expected_id):
    """Only the final provider result, session UUID and numeric usage may leave the runner."""
    results = [event for event in json_events(raw) if event.get("type") == "result"
               or ("type" not in event and "result" in event)]
    if len(results) != 1:
        message = "Claude did not return a single structured JSON result."
        diagnostic = (diagnostics + raw).lower()
        if any(s in diagnostic for s in ("not logged in", "/login", "not authenticated", "invalid api key")):
            message += " Check the native Claude CLI login."
        elif "permission denied" in diagnostic:
            message += " The CLI reported a permission denial."
        return code or 1, message, None

    event = results[0]
    usage = normalized_usage(event.get("usage"))
    try:
        session_id = claude_uuid(event.get("session_id"))
    except ValueError:
        return code or 1, "Claude returned a missing or invalid session ID.", usage
    if expected_id is not None and session_id != claude_uuid(expected_id):
        return code or 1, "Claude returned a different session ID during resumption.", usage
    metadata["claude_session_id"] = session_id
    output = event.get("result")
    if claude_failed(event):
        code = code or 1
        if not isinstance(output, str) or not output.strip():
            return code, "Claude reported an execution error.", usage
    if not isinstance(output, str):
        return code or 1, "Claude returned a result without text.", usage
    return code, output, usage


def extract_usage(agent, output):
    """Возвращает человекочитаемый ответ и только те счётчики, что сообщил CLI."""
    parser = agent_parser(agent)
    events = json_events(output)
    usage = None
    texts = []
    if parser == "codex":
        for event in events:
            if event.get("type") == "turn.completed":
                usage = normalized_usage(event.get("usage")) or usage
            item = event.get("item", {})
            if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                if isinstance(item.get("text"), str):
                    texts.append(item["text"])
    elif parser in ("claude", "agy"):
        for event in events:
            usage = normalized_usage(event.get("usage")) or usage
            text = event.get("result") if parser == "claude" else event.get("response")
            if isinstance(text, str):
                texts.append(text)
    elif parser == "opencode":
        step_usages = []
        for event in events:
            part = event.get("part", {})
            if not isinstance(part, dict):
                part = {}
            if event.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            if event.get("type") == "step_finish":
                found = normalized_usage(part.get("tokens") or event.get("tokens"))
                if found:
                    step_usages.append(found)
        if step_usages:
            usage = {}
            for step in step_usages:
                for key, count in step.items():
                    usage[key] = usage.get(key, 0) + count
    if parser == "codex" and usage is None:
        # Codex may expose a total in its human-readable footer on older versions.
        match = re.search(r"tokens used\s+([0-9][0-9 ,]*)", output, re.IGNORECASE)
        if match:
            usage = {"total_tokens": int(re.sub(r"[^0-9]", "", match.group(1)))}
    if texts:
        prefix = "...[earlier output truncated]\n" if output.startswith("...[earlier output truncated]\n") else ""
        output = prefix + "\n".join(text.strip() for text in texts if text.strip())
    return output, usage

def agent_exit_status(agent, return_code, output):
    """Trust structured CLI failure status even when the CLI exits zero."""
    parser = agent_parser(agent)
    events = json_events(output)
    if parser == "agy":
        for event in reversed(events):
            if "status" not in event and "error" not in event and "finished_reason" not in event:
                continue
            status = event.get("status")
            error = event.get("error")
            finished_reason = event.get("finished_reason")
            if error or (status is not None and status != "SUCCESS") or finished_reason in (
                    "error", "print_timeout", "interrupted"):
                return return_code if return_code else 1
            break
    if parser == "codex" and any(event.get("type") == "turn.failed" for event in events):
        return return_code if return_code else 1
    if parser == "claude" and any(claude_failed(event) for event in events):
        return return_code if return_code else 1
    return return_code

def register_child(request_id, pid):
    with MCP_STATE_LOCK:
        ACTIVE_CHILD_GROUPS.add(pid)
        if request_id is not None:
            ACTIVE_CHILDREN_BY_REQUEST.setdefault(request_id, set()).add(pid)

def unregister_child(request_id, pid):
    with MCP_STATE_LOCK:
        ACTIVE_CHILD_GROUPS.discard(pid)
        if request_id is not None:
            children = ACTIVE_CHILDREN_BY_REQUEST.get(request_id)
            if children:
                children.discard(pid)
                if not children:
                    ACTIVE_CHILDREN_BY_REQUEST.pop(request_id, None)

def signal_child_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except OSError:
        pass

def escalate_child_group(pid):
    with MCP_STATE_LOCK:
        active = pid in ACTIVE_CHILD_GROUPS
    if active:
        signal_child_group(pid, signal.SIGKILL)

def cancel_request(request_id):
    with MCP_STATE_LOCK:
        cancel_event = MCP_REQUESTS.get(request_id)
        if cancel_event is None:
            return False
        cancel_event.set()
    terminate_request_children(request_id)
    return True


def terminate_request_children(request_id):
    with MCP_STATE_LOCK:
        pids = list(ACTIVE_CHILDREN_BY_REQUEST.get(request_id, ()))
    for pid in pids:
        signal_child_group(pid, signal.SIGTERM)
        escalation = threading.Timer(5, escalate_child_group, args=(pid,))
        escalation.daemon = True
        escalation.start()

USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens", "reasoning_tokens", "total_tokens")
USAGE_LABELS = {"input_tokens": "input", "output_tokens": "output", "cached_input_tokens": "cached input",
                "cache_write_tokens": "cache write", "reasoning_tokens": "reasoning", "total_tokens": "total"}

def usage_summary(usage):
    if not usage:
        return "Token usage: not reported by CLI."
    fields = ["{} {}".format(usage[key], USAGE_LABELS[key]) for key in USAGE_FIELDS if key in usage]
    return "Token usage: {} (reported by CLI).".format(", ".join(fields))

def usage_groups(database, where, values, limit, offset=0):
    # SUM preserves NULL when a provider never reported a counter; COUNT tracks coverage.
    metrics = ", ".join(f"SUM({key}) AS {key}, COUNT({key}) AS n_{key}" for key in USAGE_FIELDS)
    rows = database.execute(f"""SELECT agent, model, COUNT(*) AS calls, SUM(usage_reported) AS reported,
        SUM(duration_seconds) AS duration_seconds, {metrics} FROM agent_calls {where}
        GROUP BY agent, model ORDER BY MIN(id) LIMIT ? OFFSET ?""", [*values, limit + 1, offset]).fetchall()
    groups = []
    for row in rows[:limit]:
        groups.append({"agent": row["agent"], "model": row["model"], "calls": row["calls"],
                       "reported": row["reported"], "duration_seconds": row["duration_seconds"],
                       "present": {key: row["n_" + key] for key in USAGE_FIELDS},
                       "sums": {key: row[key] for key in USAGE_FIELDS}})
    return groups, offset + limit if len(rows) > limit else None


def counter_text(group):
    """Выводит сумму и покрытие (сообщивших вызовов / всех вызовов) для каждого счётчика."""
    parts = []
    for field in USAGE_FIELDS:
        present = group["present"][field]
        if present:
            parts.append("{} {} ({}/{})".format(USAGE_LABELS[field], group["sums"][field], present, group["calls"]))
        else:
            parts.append("{} unavailable (0/{})".format(USAGE_LABELS[field], group["calls"]))
    return ", ".join(parts)

def group_line(group):
    return "{} / {}: {} calls, {} with usage reported | {}".format(
        group["agent"], group["model"], group["calls"], group["reported"], counter_text(group))

def usage_budget(database, task_id):
    row = None
    if database is not None:
        row = database.execute("SELECT calls_reserved, agents_json FROM task_agent_budgets WHERE task_id=?",
                               (task_id,)).fetchone()
    return {"calls_used": row[0] if row else 0, "max_calls": MAX_SESSION_AGENT_CALLS,
            "peers_used": len(json.loads(row[1])) if row else 0, "max_peers": MAX_SESSION_PEERS}


def budget_text(task_id, budget):
    return ("Task agent budget ({}): {calls_used}/{max_calls} calls used; "
            "{peers_used}/{max_peers} distinct peer agents.").format(task_id, **budget)


def session_budget_line(task_id, path=None):
    path = path or USAGE_DB
    if os.path.isfile(path):
        with open_db(path) as database:
            return budget_text(task_id, usage_budget(database, task_id))
    return budget_text(task_id, usage_budget(None, task_id))


def usage_data(args, *, path=None):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    task_id = required_task_id(args) if "task_id" in args else None
    limit, offset, group_offset = args.get("limit", 20), args.get("offset", 0), args.get("group_offset", 0)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    if any(type(n) is not int or not 0 <= n < 2**63 for n in (offset, group_offset)):
        raise ValueError("offset and group_offset must be nonnegative SQLite integers")
    if group_offset and not task_id:
        raise ValueError("group_offset requires a task_id")
    filters, values = [], []
    for key in ("agent", "model", "repository"):
        if key in args:
            value = args[key]
            if not isinstance(value, str) or not value:
                raise ValueError(f"{key} must be a non-empty string")
            filters.append("task_id IN (SELECT task_id FROM tasks WHERE repository=?)"
                           if key == "repository" else key + "=?")
            values.append(value)
    where = "WHERE " + " AND ".join(filters) if filters else ""
    task_where = where + (" AND " if where else "WHERE ") + "task_id=?"
    data = {"limit": limit, "offset": offset, "next_offset": None}
    if task_id:
        data.update(task_id=task_id, groups=[], calls=[], group_offset=group_offset,
                    next_group_offset=None, total_calls=0, budget=usage_budget(None, task_id))
    else:
        data["tasks"] = []
    if "session_id" in args:
        required_session_id(args)
        if not task_id:
            data["message"] = "Budgets are tracked per task_id. Pass task_id to inspect a task's budget and usage."
            return data
    path = path or USAGE_DB
    if not os.path.isfile(path):
        return data
    with open_db(path) as database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN")
        if task_id:
            values.append(task_id)
            data["budget"] = usage_budget(database, task_id)
            data["total_calls"] = database.execute("SELECT COUNT(*) FROM agent_calls " + task_where, values).fetchone()[0]
            rows = database.execute("SELECT * FROM agent_calls " + task_where + " ORDER BY id LIMIT ? OFFSET ?",
                                    [*values, limit, offset])
            for row in rows:
                call = {key: row[key] for key in ("id", "created_at", "agent", "model", "mode", "duration_seconds", "exit_code")}
                call["timed_out"] = bool(row["timed_out"])
                call["usage"] = {key: row[key] for key in USAGE_FIELDS if row[key] is not None} or None
                data["calls"].append(call)
            if offset + limit < data["total_calls"]:
                data["next_offset"] = offset + limit
            data["groups"], data["next_group_offset"] = usage_groups(database, task_where, values, limit, group_offset)
        else:
            rows = database.execute(f"""SELECT task_id, MIN(created_at) AS first_seen, COUNT(*) AS calls,
                SUM(usage_reported) AS reported FROM agent_calls {where} GROUP BY task_id
                ORDER BY MAX(id) DESC LIMIT ? OFFSET ?""", [*values, limit + 1, offset]).fetchall()
            for row in rows[:limit]:
                task = dict(row)
                task["groups"], task["next_group_offset"] = usage_groups(database, task_where, [*values, task["task_id"]], 4)
                data["tasks"].append(task)
            if len(rows) > limit:
                data["next_offset"] = offset + limit
    return data


def usage_report(args, *, structured=False):
    data = usage_data(args)
    if "message" in data:
        lines = [data["message"]]
    elif "task_id" in data:
        task_id = data["task_id"]
        lines = [f"Usage for task_id {task_id} ({data['total_calls']} calls).", budget_text(task_id, data["budget"])]
        for call in data["calls"]:
            timeout = " / timed out" if call["timed_out"] else ""
            lines.append("- {created_at} | {agent} | {mode} / {model} | exit {exit_code}{timeout} | "
                         "{duration_seconds:.1f}s | {usage_text}".format(**call, timeout=timeout, usage_text=usage_summary(call["usage"])))
        lines.extend("- " + group_line(group) for group in data["groups"])
        lines.append("Cache counters are shown as each provider reports them.")
        if data["next_group_offset"] is not None:
            lines.append(f"More model groups at group_offset {data['next_group_offset']}.")
    elif data["tasks"]:
        lines = ["Recent task usage. Counters are grouped by agent and requested model."]
        for task in data["tasks"]:
            lines.append("- {first_seen} | task_id={task_id} | {calls} calls, {reported} with usage reported".format(**task))
            lines.extend("  - " + group_line(group) for group in task["groups"])
            if task["next_group_offset"] is not None:
                lines.append(f"  Additional groups available with this task_id and group_offset {task['next_group_offset']}.")
    else:
        lines = ["No usage records on this page."]
    if data["next_offset"] is not None:
        lines.append(f"Next page at offset {data['next_offset']}.")
    readable = "\n".join(lines)
    return json_result(data, readable=readable) if structured else readable


def read_bounded_stream(stream, max_bytes=MAX_RAW_OUTPUT, *, received_output=None):
    """Читает поток в кольцевой буфер, не позволяя бесконечному выводу исчерпать память."""
    chunks = deque()
    total = 0
    truncated = False
    lock = threading.Lock()

    def collect():
        nonlocal total, truncated
        read = getattr(stream, "read1", stream.read)
        try:
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                if received_output is not None:
                    received_output.set()
                with lock:
                    if len(chunk) >= max_bytes:
                        if total > 0 or len(chunk) > max_bytes:
                            truncated = True
                        chunks.clear()
                        chunks.append(chunk[-max_bytes:])
                        total = max_bytes
                        continue
                    chunks.append(chunk)
                    total += len(chunk)
                    excess = total - max_bytes
                    if excess > 0:
                        truncated = True
                        while excess > 0 and chunks:
                            head = chunks[0]
                            if len(head) <= excess:
                                chunks.popleft()
                                total -= len(head)
                                excess -= len(head)
                            else:
                                chunks[0] = head[excess:]
                                total -= excess
                                excess = 0
        except OSError:
            pass

    def text():
        with lock:
            body = b"".join(chunks).decode("utf-8", errors="replace")
            was_truncated = truncated
        if was_truncated:
            return "...[earlier output truncated]\n" + body
        return body

    return collect, text


def drain_reader(reader, pid):
    """Дожидается закрытия stdout и принудительно останавливает потомков, удерживающих канал."""
    reader.join(timeout=1)
    if reader.is_alive():
        signal_child_group(pid, signal.SIGTERM)
        reader.join(timeout=1)
        if reader.is_alive():
            signal_child_group(pid, signal.SIGKILL)
            reader.join(timeout=0.5)


def stop_remaining_group(pid):
    """Reap the worker's remaining helpers even when they closed their pipes."""
    try:
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            os.killpg(pid, 0)
            time.sleep(0.025)
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def execute(agent, task, mode, cwd, timeout, profile=None, task_id=None,
            request_id=None, cancel_event=None, *, resume_session_id=None, metadata=None,
            lock_fd=None, model_override=None, log_activity=None, isolated_record=None):
    """Запускает группу процессов и не отдаёт дочернему процессу stdin MCP."""
    started = time.monotonic()
    task_id = resolve_task_id(task_id)
    if cancel_event is not None and cancel_event.is_set():
        return 130, "Cancelled before agent launch.", False, {}, False
    env = task_git.worktree_environment() if mode == "implement" else os.environ.copy()
    env["NO_COLOR"] = "1"
    managed_claude = metadata is not None and agent_parser(agent) == "claude" and mode == "implement"
    model = agent_model(agent, profile, mode) if model_override is None else model_override
    image = (EXECUTION.get("claude_worker_image")
             if mode == "implement" and agent_parser(agent) == "claude" else None)
    if image:
        if isolated_record is None or lock_fd is None:
            raise ValueError("Isolated implementation requires a leased, assigned task worktree")
        fields = ("repository", "relative_cwd", "worktree", "branch", "base_commit")
        launch = dict(record={k: isolated_record[k] for k in fields}, binary=agent_binary(agent),
                      state_root=os.path.join(os.path.dirname(USAGE_DB), "isolated-tasks"), image=image,
                      original_assignment=isolated_record["description"] if resume_session_id else None,
                      prompt=task, model=model or None, resume=resume_session_id, timeout=timeout)
        command = [sys.executable, "-I", os.path.join(os.path.dirname(os.path.realpath(__file__)),
                   "isolated_worker.py"), json.dumps(launch)]
    else:
        command = cli_command(agent, task, mode, profile, resume_session_id=resume_session_id, model_override=model)
    managed = lock_fd is not None
    launcher = ([sys.executable, "-I", os.path.join(os.path.dirname(os.path.realpath(__file__)), "native_guard.py"),
                 str(lock_fd)] if managed else command)
    process = subprocess.Popen(launcher, cwd=cwd, env=env, stdin=subprocess.PIPE if managed else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE if managed_claude else subprocess.STDOUT,
        pass_fds=(lock_fd,) if lock_fd is not None else (), start_new_session=True)
    register_child(request_id, process.pid)
    streams = [(process.stdout, MAX_RAW_OUTPUT)]
    if managed_claude:
        # stderr can contain diagnostics that resemble JSON protocol messages.
        streams.append((process.stderr, 8192))
    readers = []
    received_output = threading.Event() if log_activity else None
    for stream, size in streams:
        collect, read_text = read_bounded_stream(stream, size, received_output=received_output)
        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        readers.append((stream, reader, read_text))
    def finish(code, timed_out=False, notice=None):
        for _, reader, _ in readers:
            drain_reader(reader, process.pid)
        raw = readers[0][2]()
        if (image and code == isolated_worker.TRANSFER_PENDING_EXIT
                and raw == isolated_worker.TRANSFER_PENDING_MARKER + "\n"):
            output = ("The isolated Git transfer is pending. Use recover_task with worker_stopped and "
                      "complete_pending_transfer set to true to recover it for manual review.")
            usage = None
        elif managed_claude:
            code, output, usage = managed_claude_result(code, raw, readers[1][2](), metadata, resume_session_id)
        else:
            code = agent_exit_status(agent, code, raw)
            output, usage = extract_usage(agent, raw)
        if notice:
            output += "\n" + notice
        saved = True
        try:
            store_usage(task_id, agent, model or "cli-default", mode,
                        code, timed_out, time.monotonic() - started, usage)
        except Exception as exc:
            saved = False
            sys.stderr.write("agent-orchestrator: unable to save usage metrics: {}\n".format(redact_text(str(exc))))
            sys.stderr.flush()
        return code, redact_text(output)[-MAX_OUTPUT:], timed_out, usage, saved
    try:
        if managed:
            process.stdin.write(json.dumps(command).encode() + b"\n")
            process.stdin.flush()
        deadline = time.monotonic() + timeout
        next_report, reports = time.monotonic(), 0
        if log_activity:
            log_activity("Started the native worker.")
        while process.poll() is None:
            now = time.monotonic()
            if (cancel_event is not None and cancel_event.is_set()) or now >= deadline:
                signal_child_group(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=SHUTDOWN_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    signal_child_group(process.pid, signal.SIGKILL)
                    process.wait()
                if cancel_event is None or not cancel_event.is_set():
                    return finish(124, timed_out=True, notice=f"Timed out after {timeout} seconds; process group was stopped.")
                break
            if received_output is not None and reports < 30 and now >= next_report and received_output.is_set():
                received_output.clear()
                log_activity("Received worker output.")
                reports += 1
                next_report = now + 30
            try:
                process.wait(timeout=min(0.25, deadline - now))
            except subprocess.TimeoutExpired:
                continue
        if cancel_event is not None and cancel_event.is_set():
            return finish(130, notice="Agent call cancelled.")
        return finish(process.returncode)
    finally:
        if process.stdin is not None:
            with contextlib.suppress(BrokenPipeError):
                process.stdin.close()
        if metadata is not None:
            try:
                stop_remaining_group(process.pid)
            finally:
                process.wait()
        # Closing a BufferedReader while a daemon reader is blocked in read()
        # deadlocks on Python's internal I/O lock if a grandchild kept stdout open.
        for stream, reader, _ in readers:
            if not reader.is_alive():
                with contextlib.suppress(OSError):
                    stream.close()
        unregister_child(request_id, process.pid)

def consultation_command(agent, task, profile=None):
    # Планировщик OpenCode работает для чтения; у Claude и agy есть явные режимы плана.
    return cli_command(agent, task, "research", profile)

def consult(args, request_id=None, cancel_event=None):
    task, path = validate_args(args)
    task_id = required_task_id(args)
    session_id = required_session_id(args)
    profile = args.get("profile")
    if profile is not None and profile not in PROFILES:
        raise ValueError("unknown model profile: {}".format(profile))
    agents = args.get("agents")
    if not isinstance(agents, list) or len(agents) < 2 or len(agents) > MAX_CONSULTANTS:
        raise ValueError("agents must contain two or three distinct names")
    if len(set(agents)) != len(agents) or any(a not in available_agents() for a in agents):
        raise ValueError("agents must be distinct installed peer agents")
    reserve_agent_calls(task_id, agents)
    prompt = task + "\n\nRead-only consultation: do not edit files or run commands that change project state. Give reasoning, risks, and a recommended approach."
    results = {}
    lines = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as pool:
        futures = {pool.submit(execute, a, prompt, "research", path, CONSULT_TIMEOUT, profile,
                               task_id, request_id, cancel_event): a for a in agents}
        for future in concurrent.futures.as_completed(futures):
            agent = futures[future]
            value = {"agent": agent, "model": agent_model(agent, profile, "research") or "cli-default"}
            try:
                code, body, timed_out, usage, saved = future.result()
                value.update(exit_code=code, timed_out=timed_out, usage=usage or None,
                             usage_saved=saved, output=body)
                lines[agent] = "### {} — exit {}, {}; usage record {}\n{}".format(
                    agent, code, "timed out" if timed_out else "done", "saved" if saved else "not saved", body)
            except Exception as exc:
                value.update(exit_code=None, error=redact_text(str(exc))[:2000])
                lines[agent] = "### {} — launch error\n{}".format(agent, value["error"])
            results[agent] = value
    ordered = [results[a] for a in agents]
    failed = all(item["exit_code"] != 0 or item.get("timed_out") for item in ordered)
    readable = "Task ID: {}\n\n{}".format(task_id, "\n\n".join(lines[a] for a in agents))
    return json_result({"task_id": task_id, "session_id": session_id, "results": ordered}, failed, readable)


def task_summary(record):
    return {key: value for key, value in record.items() if key not in ("description", "output")}


def run_claimed_implementation(record, prompt, lock_fd, cancel_event, *, correction=False):
    """Run only inside the independent supervisor, with the task's execution lease held."""
    task_id, agent = record["task_id"], record["agent"]
    started = time.monotonic()
    metadata = {}
    output, error, usage, code, timed_out = "", None, None, None, False

    def log_activity(message):
        task_store.append_log(USAGE_DB, task_id, message)

    try:
        if not cancel_event.is_set():
            log_activity("Verifying the existing worktree." if correction else "Preparing the task worktree.")
            cwd = task_git.verify(record) if correction else task_git.create(record)
            isolated = EXECUTION.get("claude_worker_image") and agent_parser(agent) == "claude"
            if isolated:
                prompt += ("\n\nUse the worktree MCP tool for reading, editing, tests, builds and local commits. "
                           "Your assigned checkout is /work. Read the applicable repository instructions there. "
                           "Leave results for review. Summarize the changes and checks.")
            else:
                prompt += ("\n\nWork only in this worktree. Leave the changes for review. Do not commit, push, "
                           "merge or alter other worktrees. Summarize changes and the checks you ran.")
            code, output, timed_out, usage, saved = execute(
                agent, prompt, "implement", cwd, EXECUTION["timeout_seconds"], record["profile"], task_id,
                cancel_event=cancel_event, metadata=metadata, lock_fd=lock_fd, log_activity=log_activity,
                resume_session_id=record["claude_session_id"] if correction else None,
                model_override="" if record["model"] == "cli-default" else record["model"],
                **({"isolated_record": record} if isolated else {}))
            if code == 0:
                task_git.verify(record)
            else:
                error = "Execution timed out" if timed_out else f"Worker exited with code {code}"
            if not saved:
                output += "\nUsage ledger write did not complete."
    except Exception as exc:
        error = redact_text(str(exc)) or type(exc).__name__

    cancelled = cancel_event.is_set()
    status = "cancelled" if cancelled else ("failed" if error else "awaiting_review")
    return task_store.finish(USAGE_DB, task_id, status=status, output=redact_text(output),
                             error="Execution cancelled" if cancelled else error, usage=usage,
                             exit_code=code, timed_out=timed_out,
                             claude_session_id=metadata.get("claude_session_id"),
                             duration_seconds=time.monotonic() - started)


def delegate_implementation(args, task, path):
    task_id, chat_id = required_task_id(args), required_session_id(args)
    agent = args["agent"]
    description = redact_text(task)
    title = args.get("title", description.strip().splitlines()[0][:200])
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValueError("title must be 1 to 200 characters")
    binding = {"description": description, "title": redact_text(title), "chat_id": chat_id, "agent": agent,
               "dependencies": args.get("dependencies", []), "parent_task_id": args.get("parent_task_id")}
    record = task_store.find(USAGE_DB, task_id)
    if record is None:
        profile = args.get("profile") or DEFAULT_PROFILE
        planned = task_git.plan(path, agent, EXECUTION["worktree_root"])
        if os.path.commonpath([planned["repository"], HOME]) != HOME:
            raise ValueError("the repository root must be inside the home folder")
        # Start the consumer before the commit so EOF immediately after enqueue is safe.
        task_service.ensure_service(USAGE_DB)
        try:
            record = task_store.create(USAGE_DB, dict(planned, **binding, task_id=task_id, profile=profile,
                                       model=agent_model(agent, profile, "implement") or "cli-default"), prompt=task)
        except task_store.DuplicateTask:
            record = task_store.get(USAGE_DB, task_id)
        else:
            return json_result(task_summary(record), record["status"] in ("failed", "cancelled"))
    original_path = os.path.normpath(os.path.join(record["repository"], record["relative_cwd"]))
    if (path != original_path or any(record[key] != value for key, value in binding.items())
            or ("profile" in args and args["profile"] != record["profile"])):
        raise ValueError("task_id belongs to a different submission")
    if record["status"] in ("queued", "changes_requested", "running"):
        task_service.ensure_service(USAGE_DB)
    return json_result(task_summary(record), record["status"] in ("failed", "cancelled"))


def check_pending_checkout(record):
    if task_git.publication_checkout_pending(record, record["integration_branch"], record["integration_base"],
                                             record["integration_commit"]):
        raise ValueError("The target checkout has a pending publication. Retry integrate_task with the saved "
                         "review ID, integration_branch and integration_base before changing the request.")


def integrate_task(record, args):
    task_id = record["task_id"]
    target, expected = args.get("target_branch"), args.get("expected_head")
    if not isinstance(target, str) or not target or not isinstance(expected, str) or not re.fullmatch(
            r"(?:[a-f0-9]{40}|[a-f0-9]{64})", expected):
        raise ValueError("Provide the local target branch and its full expected commit ID.")
    if record["status"] not in ("approved", "integrated"):
        raise ValueError("Approve the task before integrating it.")
    commit = record.get("integration_commit")
    same_request = target == record.get("integration_branch") and expected == record.get("integration_base")
    if commit and record["status"] == "approved" and task_git.integration_published(
            record, record["integration_branch"], commit):
        # Git may have committed the ref update just before the bridge exited.
        record = task_store.finish_publication(USAGE_DB, task_id, commit)
    if record["status"] == "integrated":
        if not same_request:
            raise ValueError("Task already integrated. Inspect task_status for its branch and commit.")
        return record
    if not (commit and same_request):
        if commit:
            check_pending_checkout(record)
        commit = task_git.prepare_integration(record, target, expected)
        record = task_store.prepare_publication(USAGE_DB, task_id, args["review_id"], target, expected, commit)
    try:
        task_git.publish_integration(record, target, expected, commit)
    except task_git.PublishedCheckoutChanged as exc:
        warning = redact_text(str(exc))[:task_store.MAX_ERROR]
        completed = task_store.finish_publication(USAGE_DB, task_id, commit, warning=warning)
        return dict(completed, warning=warning)
    return task_store.finish_publication(USAGE_DB, task_id, commit)


def cleanup_task(record):
    if record["status"] != "integrated" or not record.get("integrated_at"):
        raise ValueError("Integrate the approved task before requesting cleanup.")
    if record.get("cleaned_at"):
        return record
    if not record.get("cleanup_requested_at"):
        task_cleanup.preflight(record)
        record = task_store.cleanup_progress(USAGE_DB, record["task_id"])
    task_cleanup.cleanup(record)
    return task_store.cleanup_progress(USAGE_DB, record["task_id"], finished=True)


def _complete_pending_transfer(record):
    image = EXECUTION.get("claude_worker_image")
    if not image or agent_parser(record["agent"]) != "claude":
        raise ValueError("Recovery requires an isolated Claude worker")
    task_id = record["task_id"]
    recovered = record["status"] == "awaiting_review" and task_store.transfer_was_recovered(USAGE_DB, task_id)
    if record["status"] != "failed" and not recovered:
        raise ValueError("Pending Git transfer recovery requires a failed task")
    task_git.verify(record)
    ident = record["branch"].rsplit("-", 1)[-1]
    attempt = Path(USAGE_DB).parent / "isolated-tasks" / ident / "attempt"
    pending = attempt / "pending.json"
    if recovered:
        pending.unlink(missing_ok=True)
        return record
    if not pending.is_file() or not (attempt / "git").is_dir() or not (attempt / "gitfile").is_file():
        raise ValueError("No preserved pending Git transfer was found for this task")
    saved = isolated_git.Seed(**json.loads(pending.read_bytes()))
    with tempfile.TemporaryDirectory(prefix="strauss-recover-") as directory:
        # Docker cannot create a child mountpoint after /work has been mounted read-only.
        empty_tree = Path(directory)
        (empty_tree / ".git").touch()
        container = isolated_worker.ProjectContainer(empty_tree, attempt, image, ident, record["relative_cwd"])
        container.stop()
        isolated_git.capture(record, saved, container.git)
    # Capture can be replayed if the ledger write fails before the event is committed.
    updated = task_store.recover_transfer(USAGE_DB, task_id)
    pending.unlink(missing_ok=True)
    return updated


def task_operation(name, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if name == "list_tasks":
        return json_result(task_store.list_tasks(USAGE_DB, **args))
    task_id = required_task_id(args)
    if name == "get_logs":
        return json_result(task_store.logs(USAGE_DB, task_id, limit=args.get("limit", 20), offset=args.get("offset", 0)))
    if name in ("task_status", "task_result"):
        record = task_store.get(USAGE_DB, task_id)
        return json_result(record if name == "task_result" else task_summary(record))
    if name == "cancel_task":
        return json_result(task_summary(task_store.cancel(USAGE_DB, task_id)))
    if name == "resume_agent":
        feedback = args.get("feedback")
        if not isinstance(feedback, str) or not feedback.strip() or len(feedback) > MAX_TASK:
            raise ValueError("feedback must be a non-empty string of at most 20,000 characters")
        task_service.ensure_service(USAGE_DB)
        record = task_store.enqueue_correction(USAGE_DB, task_id, feedback, display_feedback=redact_text(feedback),
                                               max_corrections=EXECUTION["max_corrections"])
        return json_result(task_summary(record))
    with task_store.task_lock(USAGE_DB, task_id):
        record = task_store.get(USAGE_DB, task_id)
        if name == "get_diff":
            page = {key: args[key] for key in ("offset", "limit", "file_offset", "file_limit") if key in args}
            review = task_archive.review if record.get("cleaned_at") else task_git.review
            return json_result(dict(review(record, **page), task_id=task_id))
        if name == "approve_task":
            if record["status"] not in ("awaiting_review", "approved"):
                raise ValueError("only a reviewable task can be approved")
            snapshot = task_git.review(record, limit=1, file_limit=1)["review_id"]
            if args.get("review_id") != snapshot:
                raise ValueError("review_id does not match the current changes; inspect get_diff again")
            if record.get("integration_commit") and snapshot != record["approved_review_id"]:
                with task_git.repository_lock(record):
                    if task_git.integration_published(record, record["integration_branch"], record["integration_commit"]):
                        task_store.finish_publication(USAGE_DB, task_id, record["integration_commit"])
                        raise ValueError("The previous approved snapshot was already integrated.")
                    check_pending_checkout(record)
                    return json_result(task_summary(task_store.approve(
                        USAGE_DB, task_id, review_id=snapshot, supersede_unpublished=True)))
            return json_result(task_summary(task_store.approve(USAGE_DB, task_id, review_id=snapshot)))
        if name in ("integrate_task", "cleanup_task"):
            if not record["approved_review_id"] or args.get("review_id") != record["approved_review_id"]:
                raise ValueError("The supplied review ID must match the approved snapshot.")
            if name == "cleanup_task" and record.get("cleaned_at"):
                return json_result(task_summary(record))
            if name == "integrate_task" and record["status"] == "integrated":
                return json_result(task_summary(integrate_task(record, args)))
            with task_git.repository_lock(record):
                try:
                    updated = integrate_task(record, args) if name == "integrate_task" else cleanup_task(record)
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    task_store.record_operation_error(USAGE_DB, task_id, name, redact_text(str(exc)))
                    raise
            return json_result(task_summary(updated))
        if name == "recover_task":
            if args.get("worker_stopped") is not True:
                raise ValueError("recovery requires confirmation its worker stopped")
            if type(args.get("complete_pending_transfer", False)) is not bool:
                raise ValueError("complete_pending_transfer must be a boolean")
            if not args.get("complete_pending_transfer", False):
                if record["status"] != "running":
                    raise ValueError("recovery requires an interrupted running task and confirmation its worker stopped")
                return json_result(task_summary(task_store.interrupted(USAGE_DB, task_id)))
            return json_result(task_summary(_complete_pending_transfer(record)))
        raise ValueError("unknown task operation")


def agent_catalog():
    peers = []
    for key, spec in available_agents().items():
        try:
            installed = os.access(agent_binary(key), os.X_OK)
        except RuntimeError:
            installed = False
        peers.append({"agent": key, "label": spec["label"], "installed": installed,
                      "research_model": agent_model(key, mode="research") or None,
                      "implementation_model": agent_model(key, mode="implement") or None})
    data = {"orchestrator": ORCHESTRATOR, "agents": peers, "default_profile": DEFAULT_PROFILE,
            "profiles": {key: {"models": spec.get("models", {}), "description": spec.get("description", "")}
                         for key, spec in PROFILES.items()}}
    lines = [f"Current orchestrator: {ORCHESTRATOR}. Available peer agents:"]
    for peer in peers:
        lines.append("- {}: {}; complex/research: {}; implementation: {}; executable {}.".format(
            peer["agent"], peer["label"], peer["research_model"] or "CLI default",
            peer["implementation_model"] or "CLI default", "available" if peer["installed"] else "missing"))
    lines.append(f"Model profiles (default: {DEFAULT_PROFILE}):")
    lines.extend(f"- {key}: {spec['description']}" for key, spec in sorted(data["profiles"].items()))
    return json_result(data, readable="\n".join(lines))


def call_tool(name, args, request_id=None, cancel_event=None):
    if name == "agent_catalog":
        return agent_catalog()
    if name == "usage_report":
        return usage_report(args, structured=True)
    if cancel_event is not None and cancel_event.is_set():
        return text_result("Cancelled before agent launch.", True)
    if name not in ("consult_agents", "delegate_agent"):
        return task_operation(name, args)
    task, path = validate_args(args)
    if name == "consult_agents":
        return consult(args, request_id, cancel_event)
    agent, mode = args.get("agent"), args.get("mode")
    if agent not in available_agents() or mode not in ("research", "implement"):
        raise ValueError("select an agent and mode research or implement")
    profile = args.get("profile")
    if profile is not None and profile not in PROFILES:
        raise ValueError("unknown model profile: {}".format(profile))
    if mode == "implement":
        return delegate_implementation(args, task, path)
    task_id = required_task_id(args)
    session_id = required_session_id(args)
    reserve_agent_calls(task_id, [agent])
    code, output, timed_out, usage, saved = execute(
        agent, task, mode, path, CONSULT_TIMEOUT, profile, task_id, request_id, cancel_event)
    readable = "Task ID: {} (usage record {})\nAgent: {}\nExit code: {}{}\n{}".format(
        task_id, "saved" if saved else "not saved", agent, code, " (timed out)" if timed_out else "", output)
    return json_result({"task_id": task_id, "session_id": session_id, "agent": agent,
                        "model": agent_model(agent, profile, mode) or "cli-default", "exit_code": code,
                        "timed_out": timed_out, "usage": usage or None, "usage_saved": saved, "output": output},
                       code != 0 or timed_out, readable)


def run_tool_request(msg_id, params, cancel_event):
    try:
        value = call_tool(params["name"], params.get("arguments", {}), msg_id, cancel_event)
        response = value if isinstance(value, dict) else text_result(value)
    except (ValueError, TypeError) as exc:
        response = json_result({"error": redact_text(str(exc))[:2000]}, True)
    except Exception as exc:
        response = json_result({"error": redact_text("{}: {}".format(type(exc).__name__, exc))[:2000]}, True)
    with MCP_STATE_LOCK:
        if not cancel_event.is_set():
            result(msg_id, response)
        MCP_REQUESTS.pop(msg_id, None)

def handle(request, executor=None):
    if not isinstance(request, dict):
        rpc_error(None, -32600, "Invalid Request")
        return
    msg_id = request.get("id")
    method = request.get("method")
    if method == "notifications/cancelled":
        params = request.get("params", {})
        request_id = params.get("requestId") if isinstance(params, dict) else None
        if request_id is not None and not isinstance(request_id, (dict, list, bool)):
            cancel_request(request_id)
        return
    if isinstance(method, str) and method.startswith("notifications/"):
        return
    if not isinstance(method, str):
        rpc_error(msg_id, -32600, "method must be a string")
        return
    if "id" not in request:
        return
    params = request.get("params", {})
    if not isinstance(params, dict):
        rpc_error(msg_id, -32602, "params must be an object")
    elif method == "initialize":
        version = "2025-03-26" if params.get("protocolVersion") == "2025-03-26" else "2025-06-18"
        result(msg_id, {"protocolVersion": version, "capabilities": {"tools": {}},
                        "serverInfo": {"name": "agent-orchestrator", "version": "0.4.5"},
                        "instructions": "Для каждой задачи создавай свой task_id и повторяй его во всех вызовах delegate_agent и consult_agents в рамках этой задачи; session_id используется для идентификации чата. Лимит действует на одну задачу (task_id): {}. Обычно достаточно одного исполнителя; ведущий сам проверяет diff и проверки. Подключай других только при конкретном риске или нерешённом вопросе.".format(session_limit_phrase())})
    elif method == "ping":
        result(msg_id, {})
    elif method == "tools/list":
        result(msg_id, {"tools": tools_for_host()})
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in {t["name"] for t in tools_for_host()}:
            rpc_error(msg_id, -32602, "Unknown tool: {}".format(name))
            return
        if msg_id is None or isinstance(msg_id, (dict, list, bool)):
            rpc_error(msg_id, -32600, "Invalid request id")
            return
        with MCP_STATE_LOCK:
            if msg_id in MCP_REQUESTS:
                rpc_error(msg_id, -32600, "Request id is already active")
                return
            cancel_event = threading.Event()
            MCP_REQUESTS[msg_id] = cancel_event
        if executor is None:
            run_tool_request(msg_id, params, cancel_event)
        else:
            executor.submit(run_tool_request, msg_id, params, cancel_event)
    else:
        rpc_error(msg_id, -32601, "Method not found")

def stop_active_children(grace_seconds=SHUTDOWN_GRACE_SECONDS):
    """Останавливает активные группы дочерних процессов с эскалацией до SIGKILL."""
    with MCP_STATE_LOCK:
        for event in MCP_REQUESTS.values():
            event.set()
        signalled = set()
    deadline = time.monotonic() + grace_seconds
    while True:
        with MCP_STATE_LOCK:
            current = set(ACTIVE_CHILD_GROUPS)
        if not current:
            return
        for pid in current - signalled:
            signal_child_group(pid, signal.SIGTERM)
            signalled.add(pid)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    with MCP_STATE_LOCK:
        remaining = list(ACTIVE_CHILD_GROUPS)
    for pid in remaining:
        signal_child_group(pid, signal.SIGKILL)


def main():
    def stop_children(signum, frame):
        # Ignore repeated signals so the finally block can finish SIGKILL escalation.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop_children)
    signal.signal(signal.SIGINT, stop_children)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(8, EXECUTION["max_workers"] + 2)) as executor:
        try:
            for line in sys.stdin:
                try:
                    request = json.loads(line)
                except ValueError as exc:
                    rpc_error(None, -32700, "Parse error", str(exc))
                    continue
                try:
                    handle(request, executor)
                except Exception as exc:
                    request_id = request.get("id") if isinstance(request, dict) else None
                    if request_id is not None:
                        result(request_id, text_result("{}: {}".format(type(exc).__name__, exc), True))
        finally:
            stop_active_children()

if __name__ == "__main__":
    main()
