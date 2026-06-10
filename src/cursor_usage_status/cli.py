from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__

DEFAULT_ENDPOINT = "https://cursor.com/api/usage-summary"
DEFAULT_REFERER = "https://cursor.com/dashboard/usage"
CONFIG_ENV = "CURSOR_USAGE_STATUS_CONFIG"
COOKIE_ENV = "CURSOR_USAGE_COOKIE"
TOKEN_ENV = "CURSOR_WORKOS_TOKEN"

SENSITIVE_KEY_PARTS = (
    "authorization",
    "cookie",
    "refresh",
    "secret",
    "session",
    "token",
)

SENSITIVE_EXACT_KEYS = {
    "email",
    "firstname",
    "lastname",
    "name",
    "userid",
    "useremail",
    "userfirstname",
    "userlastname",
    "username",
}


class CliError(Exception):
    pass


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class UsageBucket:
    label: str
    path: str
    used: float | None = None
    limit: float | None = None
    remaining: float | None = None
    percent: float | None = None
    enabled: bool | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "path": self.path,
            "used": self.used,
            "limit": self.limit,
            "remaining": self.remaining,
            "percent": self.percent,
            "enabled": self.enabled,
        }


def default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()

    if sys.platform == "win32":
        root = os.environ.get("APPDATA")
        if root:
            return Path(root) / "cursor-usage-status" / "config.json"

    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "cursor-usage-status" / "config.json"


def normalize_cookie_input(value: str) -> str:
    text = value.strip()
    if not text:
        raise CliError("empty cookie or token")

    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    parts = [part.strip() for part in text.split(";") if part.strip()]
    for part in parts:
        if part.startswith("WorkosCursorSessionToken="):
            return part

    if "=" not in text or ";" not in text:
        token = text
        if token.startswith("WorkosCursorSessionToken="):
            return token
        return f"WorkosCursorSessionToken={token}"

    return text


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CliError(f"config file is not valid JSON: {path}: {exc}") from exc


def save_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def warn_if_config_perms_weak(path: Path) -> str | None:
    if not path.exists() or sys.platform == "win32":
        return None
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return f"warning: config file is readable by group or others: {path} mode {oct(mode)}"
    return None


def resolve_cookie(args: argparse.Namespace, config_path: Path) -> str:
    if getattr(args, "cookie", None):
        return normalize_cookie_input(args.cookie)
    if getattr(args, "token", None):
        return normalize_cookie_input(args.token)
    if os.environ.get(COOKIE_ENV):
        return normalize_cookie_input(os.environ[COOKIE_ENV])
    if os.environ.get(TOKEN_ENV):
        return normalize_cookie_input(os.environ[TOKEN_ENV])

    cfg = load_config(config_path)
    cookie = cfg.get("cookie")
    if isinstance(cookie, str) and cookie.strip():
        return normalize_cookie_input(cookie)

    raise CliError(
        "no Cursor dashboard cookie configured. Run `cursor-usage-status login`, "
        f"or set {COOKIE_ENV} or {TOKEN_ENV}."
    )


def fetch_json(endpoint: str, cookie: str, timeout: float) -> tuple[dict[str, Any], HttpResult]:
    request = urllib.request.Request(
        endpoint,
        method="GET",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": "https://cursor.com",
            "Referer": DEFAULT_REFERER,
            "User-Agent": f"cursor-usage-status/{__version__}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            result = HttpResult(
                status=response.status,
                headers={k.lower(): v for k, v in response.headers.items()},
                body=body,
            )
    except urllib.error.HTTPError as exc:
        body = exc.read()
        if exc.code in (401, 403):
            raise CliError(
                f"Cursor returned HTTP {exc.code}. Your browser session cookie likely expired. "
                "Run `cursor-usage-status login` again."
            ) from exc
        text = body.decode("utf-8", "replace")[:500]
        raise CliError(f"Cursor returned HTTP {exc.code}: {text}") from exc
    except urllib.error.URLError as exc:
        raise CliError(f"network error calling Cursor: {exc.reason}") from exc

    content_type = result.headers.get("content-type", "")
    text = body.decode("utf-8", "replace")
    if "json" not in content_type.lower() and not text.lstrip().startswith(("{", "[")):
        raise CliError(f"Cursor did not return JSON. content-type={content_type!r}")

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(f"Cursor returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CliError(f"Cursor returned JSON {type(parsed).__name__}, expected object")
    return parsed, result


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("%", "")
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def compute_percent(used: float | None, limit: float | None, explicit: float | None = None) -> float | None:
    if explicit is not None:
        return explicit * 100 if 0 <= explicit <= 1 else explicit
    if used is None or limit is None or limit <= 0:
        return None
    return used / limit * 100


def prettify_label(path: str) -> str:
    labels = {
        "individualUsage.plan": "Included total",
        "individualUsage.total": "Included total",
        "individualUsage.auto": "Auto + Composer",
        "individualUsage.autoComposer": "Auto + Composer",
        "individualUsage.composer": "Auto + Composer",
        "individualUsage.api": "API",
        "individualUsage.onDemand": "On-demand",
        "teamUsage.onDemand": "Team on-demand",
        "teamUsage.plan": "Team included",
    }
    if path in labels:
        return labels[path]
    last = path.split(".")[-1]
    out = []
    for i, ch in enumerate(last):
        if i and ch.isupper() and (last[i - 1].islower() or last[i - 1].isdigit()):
            out.append(" ")
        out.append(ch)
    text = "".join(out).replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:]


def find_percent_value(obj: dict[str, Any]) -> float | None:
    for key in ("percent", "percentage", "usagePercent", "usagePercentage", "usedPercent", "usedPercentage"):
        val = number(obj.get(key))
        if val is not None:
            return val if val <= 100 else val / 100
    return None


def extract_usage_buckets(data: dict[str, Any]) -> list[UsageBucket]:
    buckets: list[UsageBucket] = []
    seen: set[str] = set()
    skip_generic_paths: set[str] = set()

    def append(bucket: UsageBucket) -> None:
        if bucket.path in seen:
            return
        if (
            bucket.used is None
            and bucket.limit is None
            and bucket.remaining is None
            and bucket.percent is None
            and bucket.enabled is None
        ):
            return
        seen.add(bucket.path)
        buckets.append(bucket)

    def add(path: str, obj: dict[str, Any]) -> None:
        used = number(obj.get("used"))
        limit = number(obj.get("limit"))
        remaining = number(obj.get("remaining"))
        explicit_percent = find_percent_value(obj)
        percent = compute_percent(used, limit, explicit_percent)
        enabled = obj.get("enabled") if isinstance(obj.get("enabled"), bool) else None
        append(
            UsageBucket(
                label=prettify_label(path),
                path=path,
                used=used,
                limit=limit,
                remaining=remaining,
                percent=percent,
                enabled=enabled,
            )
        )

    def add_percent(label: str, path: str, value: Any, enabled: bool | None = None) -> bool:
        percent = compute_percent(None, None, number(value))
        if percent is None:
            return False
        append(UsageBucket(label=label, path=path, percent=percent, enabled=enabled))
        return True

    plan = get_path(data, "individualUsage.plan")
    if isinstance(plan, dict):
        enabled = plan.get("enabled") if isinstance(plan.get("enabled"), bool) else None
        added_plan_percent = add_percent(
            "Included total",
            "individualUsage.plan.totalPercentUsed",
            plan.get("totalPercentUsed"),
            enabled,
        )
        if added_plan_percent:
            skip_generic_paths.add("individualUsage.plan")
        else:
            add("individualUsage.plan", plan)
        add_percent(
            "Auto + Composer",
            "individualUsage.plan.autoPercentUsed",
            plan.get("autoPercentUsed"),
            enabled,
        )
        add_percent("API", "individualUsage.plan.apiPercentUsed", plan.get("apiPercentUsed"), enabled)

    known_paths = [
        "individualUsage.total",
        "individualUsage.auto",
        "individualUsage.autoComposer",
        "individualUsage.composer",
        "individualUsage.api",
        "individualUsage.onDemand",
        "teamUsage.plan",
        "teamUsage.onDemand",
    ]
    for path in known_paths:
        obj = get_path(data, path)
        if isinstance(obj, dict):
            add(path, obj)

    def walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            if (
                path not in skip_generic_paths
                and any(k in obj for k in ("used", "limit", "remaining", "percent", "percentage", "usagePercent"))
            ):
                add(path, obj)
            for key, value in obj.items():
                next_path = f"{path}.{key}" if path else str(key)
                walk(value, next_path)
        elif isinstance(obj, list):
            for i, value in enumerate(obj[:20]):
                walk(value, f"{path}[{i}]")

    walk(data, "")
    return buckets


def get_path(obj: dict[str, Any], path: str) -> Any:
    cur: Any = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def extract_display_messages(data: dict[str, Any]) -> list[str]:
    keys = (
        "autoModelSelectedDisplayMessage",
        "namedModelSelectedDisplayMessage",
        "displayMessage",
        "message",
    )
    messages: list[str] = []
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            messages.append(value.strip())
    return messages


def format_date(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = value
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(text)
        return parsed.date().isoformat()
    except ValueError:
        return value


def fmt_num(value: float | None) -> str:
    if value is None:
        return "?"
    if value.is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value:.0f}%" if abs(value - round(value)) < 0.05 else f"{value:.1f}%"


def progress_bar(percent: float | None, width: int = 24) -> str:
    if percent is None:
        return "[" + "?" * width + "]"
    pct = max(0.0, min(100.0, percent))
    filled = round(width * pct / 100)
    return "[" + "#" * filled + "." * (width - filled) + "]"


def normalized_summary(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "membershipType": data.get("membershipType"),
        "billingCycleStart": data.get("billingCycleStart"),
        "billingCycleEnd": data.get("billingCycleEnd"),
        "buckets": [bucket.to_json() for bucket in extract_usage_buckets(data)],
        "messages": extract_display_messages(data),
        "rawTopLevelKeys": sorted(str(k) for k in data.keys()),
    }


def print_human_summary(data: dict[str, Any]) -> None:
    membership = data.get("membershipType") or "unknown"
    start = format_date(data.get("billingCycleStart")) or "?"
    end = format_date(data.get("billingCycleEnd")) or "?"
    buckets = extract_usage_buckets(data)
    messages = extract_display_messages(data)

    print("Cursor usage status")
    print(f"Plan: {membership}")
    print(f"Billing cycle: {start} to {end}")
    print("")

    if not buckets:
        print("No known usage buckets found in the response.")
        print("Run with --raw to inspect the redacted response shape.")
    else:
        for bucket in buckets:
            used_part = ""
            if bucket.used is not None or bucket.limit is not None:
                used_part = f" {fmt_num(bucket.used)} / {fmt_num(bucket.limit)}"
            remaining_part = f", remaining {fmt_num(bucket.remaining)}" if bucket.remaining is not None else ""
            enabled_part = ""
            if bucket.enabled is not None:
                enabled_part = ", enabled" if bucket.enabled else ", disabled"
            print(f"{bucket.label}: {fmt_pct(bucket.percent)} {progress_bar(bucket.percent)}{used_part}{remaining_part}{enabled_part}")

    if messages:
        print("")
        for message in messages:
            print(message)


def is_sensitive_key(key: Any) -> bool:
    key_text = str(key).lower()
    normalized = "".join(ch for ch in key_text if ch.isalnum())
    return normalized in SENSITIVE_EXACT_KEYS or any(part in key_text for part in SENSITIVE_KEY_PARTS)


def redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            if is_sensitive_key(key):
                out[key] = "[redacted]"
            else:
                out[key] = redact_json(child)
        return out
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    return value


def command_login(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    if args.cookie:
        cookie = normalize_cookie_input(args.cookie)
    elif args.token:
        cookie = normalize_cookie_input(args.token)
    elif args.stdin:
        cookie = normalize_cookie_input(sys.stdin.read())
    else:
        cookie = normalize_cookie_input(
            getpass.getpass("Paste full Cookie header or WorkosCursorSessionToken: ")
        )

    if not args.no_verify:
        fetch_json(args.endpoint, cookie, args.timeout)

    data = {
        "cookie": cookie,
        "endpoint": args.endpoint,
        "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "note": "Unofficial Cursor dashboard session cookie. Treat like a password.",
    }
    save_config(config_path, data)
    print(f"Saved Cursor dashboard session to {config_path}")
    return 0


def command_logout(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    if config_path.exists():
        config_path.unlink()
        print(f"Removed {config_path}")
    else:
        print(f"No config file found at {config_path}")
    return 0


def command_config_path(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    print(config_path)
    return 0


def command_status(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    warning = warn_if_config_perms_weak(config_path)
    if warning:
        print(warning, file=sys.stderr)

    cookie = resolve_cookie(args, config_path)
    endpoint = args.endpoint
    if not args.endpoint_set:
        cfg = load_config(config_path)
        endpoint_value = cfg.get("endpoint")
        if isinstance(endpoint_value, str) and endpoint_value.strip():
            endpoint = endpoint_value

    data, _ = fetch_json(endpoint, cookie, args.timeout)

    if args.raw:
        payload = data if args.no_redact else redact_json(data)
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif args.json:
        print(json.dumps(normalized_summary(data), indent=2, sort_keys=True))
    else:
        print_human_summary(data)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cursor-usage-status",
        description="Unofficial CLI for Cursor dashboard usage status.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", help=f"config path, default uses {CONFIG_ENV} or the user config dir")
        p.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="Cursor usage summary endpoint")
        p.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds")

    status = sub.add_parser("status", help="show usage status")
    add_common(status)
    status.add_argument("--cookie", help="full Cookie header or WorkosCursorSessionToken")
    status.add_argument("--token", help="WorkosCursorSessionToken value")
    status.add_argument("--json", action="store_true", help="print normalized JSON")
    status.add_argument("--raw", action="store_true", help="print raw Cursor response, redacted by default")
    status.add_argument("--no-redact", action="store_true", help="with --raw, print raw response without redaction")
    status.set_defaults(func=command_status)

    login = sub.add_parser("login", help="save a Cursor dashboard session cookie")
    add_common(login)
    login.add_argument("--cookie", help="full Cookie header or WorkosCursorSessionToken")
    login.add_argument("--token", help="WorkosCursorSessionToken value")
    login.add_argument("--stdin", action="store_true", help="read cookie or token from stdin")
    login.add_argument("--no-verify", action="store_true", help="save without calling Cursor first")
    login.set_defaults(func=command_login)

    logout = sub.add_parser("logout", help="delete saved session cookie")
    logout.add_argument("--config", help=f"config path, default uses {CONFIG_ENV} or the user config dir")
    logout.set_defaults(func=command_logout)

    config_path = sub.add_parser("config-path", help="print config path")
    config_path.add_argument("--config", help=f"config path, default uses {CONFIG_ENV} or the user config dir")
    config_path.set_defaults(func=command_config_path)

    parser.set_defaults(func=command_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_args = list(argv if argv is not None else sys.argv[1:])
    commands = {"status", "login", "logout", "config-path"}
    if not raw_args or (raw_args[0] not in commands and raw_args[0] not in {"-h", "--help", "--version"}):
        raw_args = ["status", *raw_args]

    args = parser.parse_args(raw_args)

    if not hasattr(args, "endpoint"):
        args.endpoint = DEFAULT_ENDPOINT
    args.endpoint_set = "--endpoint" in raw_args

    try:
        return args.func(args)
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
