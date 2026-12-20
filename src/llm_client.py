"""The only file that talks to a model or parses a tool call.

Three backends, one shape. `config` decides which; nothing above this line knows
there is a choice, which is what keeps `agent.py` free of backend details.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from openai import OpenAI

from . import config


def vertex_access_token() -> str:
    import google.auth
    import google.auth.transport.requests

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    credentials.refresh(google.auth.transport.requests.Request())
    return credentials.token


AWS_CLI_TIMEOUT_S = 30.0
BEDROCK_TOKEN_HOST = "bedrock.amazonaws.com"
BEDROCK_TOKEN_PREFIX = "bedrock-api-key-"
STRAY_MARKER = re.compile("\\s*<\uff5cDSML\uff5cfunction_calls>?\\s*\\Z")
"""DeepSeek's tool-call opener, which can be left at the end of a tool-call turn's text."""


def aws_cli_credentials() -> dict[str, str]:
    """The credentials the AWS CLI is logged in with, read per call and never written down."""
    program = shutil.which("aws")
    if program is None:
        raise RuntimeError("the AWS CLI is not on PATH, and the Bedrock token is signed from its login")
    exported = subprocess.run(
        [program, "configure", "export-credentials", "--format", "process"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=AWS_CLI_TIMEOUT_S,
    )
    if exported.returncode != 0:
        raise RuntimeError(f"the AWS CLI exported no credentials: {exported.stderr.strip()[:300]}")
    return json.loads(exported.stdout)


def signing_key(secret: str, day: str, region: str, service: str) -> bytes:
    """The SigV4 key for one day, region and service."""
    key = ("AWS4" + secret).encode()
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def signed_bearer_token(credentials: dict[str, str], region: str, now: datetime, lifetime_s: int) -> str:
    """A Bedrock bearer token: a presigned CallWithBearerToken URL, base64-encoded.

    It carries a signature and an expiry, never the secret key."""
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/{region}/bedrock/aws4_request"
    query = {
        "Action": "CallWithBearerToken",
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{credentials['AccessKeyId']}/{scope}",
        "X-Amz-Date": stamp,
        "X-Amz-Expires": str(lifetime_s),
        "X-Amz-SignedHeaders": "host",
    }
    if credentials.get("SessionToken"):
        query["X-Amz-Security-Token"] = credentials["SessionToken"]
    canonical = "&".join(f"{quote(name, safe='')}={quote(query[name], safe='')}" for name in sorted(query))
    request = "\n".join(
        ("POST", "/", canonical, f"host:{BEDROCK_TOKEN_HOST}", "", "host", hashlib.sha256(b"").hexdigest())
    )
    to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()))
    key = signing_key(credentials["SecretAccessKey"], stamp[:8], region, "bedrock")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    url = f"{BEDROCK_TOKEN_HOST}/?{canonical}&X-Amz-Signature={signature}&Version=1"
    return BEDROCK_TOKEN_PREFIX + base64.b64encode(url.encode()).decode()


def bedrock_access_token() -> str:
    return signed_bearer_token(
        aws_cli_credentials(), config.BEDROCK_REGION, datetime.now(timezone.utc), config.BEDROCK_TOKEN_LIFETIME_S
    )


def api_key() -> str:
    if config.PROVIDER == "bedrock":
        return bedrock_access_token()
    if config.PROVIDER == "vertex":
        return vertex_access_token()
    return config.API_KEY or "not-needed"


def make_client() -> OpenAI:
    missing = config.missing_settings()
    if missing:
        raise RuntimeError(
            "Missing settings: " + ", ".join(missing) + ". Copy .env.example to .env and fill it in."
        )
    return OpenAI(
        base_url=config.API_BASE_URL,
        api_key=api_key(),
        timeout=config.MODEL_TIMEOUT_S,
        max_retries=config.MODEL_MAX_RETRIES,
    )


def drop_stray_marker(message: Any) -> None:
    """Take the marker off a turn whose tool calls were parsed.

    A turn with the marker and no parsed call is a tool call that got lost, so its
    text is left as the model sent it."""
    if getattr(message, "tool_calls", None) and message.content:
        message.content = STRAY_MARKER.sub("", message.content)


def chat(
    client: OpenAI,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> Any:
    request: dict[str, Any] = {
        "model": model or config.MODEL,
        "messages": messages,
        "temperature": config.MODEL_TEMPERATURE,
    }
    if tools:
        request["tools"] = tools
        request["tool_choice"] = "auto"
    response = client.chat.completions.create(**request)
    for choice in response.choices:
        drop_stray_marker(choice.message)
    return response


def parse_tool_calls(message: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for call in getattr(message, "tool_calls", None) or []:
        raw = call.function.arguments or "{}"
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError:
            arguments = {"__unparsable_arguments__": raw}
        calls.append({"id": call.id, "name": call.function.name, "arguments": arguments})
    return calls


def message_to_dict(message: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
    if getattr(message, "tool_calls", None):
        payload["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.function.name,
                    "arguments": call.function.arguments or "{}",
                },
            }
            for call in message.tool_calls
        ]
    return payload


LOOPBACK_SETTINGS = (
    "PROVIDER", "API_BASE_URL", "MODEL", "GEMINI_MODEL", "MODEL_TEMPERATURE", "MODEL_TIMEOUT_S", "MODEL_MAX_RETRIES",
    "BEDROCK_REGION", "BEDROCK_TOKEN_LIFETIME_S",
)
DOCUMENTED_SIGNING_KEY = "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9"
DOCUMENTED_SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
"""AWS's published SigV4 example: this secret, 20150830, us-east-1 and iam give that key."""
BOTOCORE_SIGNATURE = "073f03608e9cb1876aede4512226029402f2a2fbc46eec3d8cc6e5078bfe9156"
BOTOCORE_SESSION_SIGNATURE = "fd7ab4a5d901df07506a15ddcf26844ccb83a287fd2270496d5ff69a7183920b"
"""What botocore 1.45.5 signs for the two logins `_token_checks` uses, at the same time."""
FAILING_PROMPT = "answer with a server error"
SLOW_PROMPT = "answer after the client stopped waiting"
STRAY_PROMPT = "call a tool and leave the marker in the text"
LOST_PROMPT = "leave the marker in the text and call no tool"
MARKED_TEXT = "I will list the layers.\n\n<\uff5cDSML\uff5cfunction_calls"
SLOW_S = 1.5
PROBE_SPEC = {
    "type": "function",
    "function": {
        "name": "list_datasets",
        "description": "loopback probe",
        "parameters": {"type": "object", "properties": {"verbose": {"type": "boolean"}}},
    },
}
LOOPBACK_COMPLETION = {
    "id": "chatcmpl-loopback",
    "object": "chat.completion",
    "created": 0,
    "model": "loopback",
    "choices": [{
        "index": 0,
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call-loopback",
                "type": "function",
                "function": {"name": "list_datasets", "arguments": "{\"verbose\": true}"},
            }],
        },
    }],
}


def _loopback(seen: list[dict[str, Any]]) -> Any:
    """A local endpoint that records every request body and answers like a chat server."""
    import http.server
    import time

    class Endpoint(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            seen.append({"path": self.path, "body": body, "authorization": self.headers.get("Authorization")})
            prompt = (body.get("messages") or [{}])[-1].get("content")
            if prompt == SLOW_PROMPT:
                time.sleep(SLOW_S)
            failing = prompt == FAILING_PROMPT
            completion = json.loads(json.dumps(LOOPBACK_COMPLETION))
            if prompt in (STRAY_PROMPT, LOST_PROMPT):
                completion["choices"][0]["message"]["content"] = MARKED_TEXT
            if prompt == LOST_PROMPT:
                del completion["choices"][0]["message"]["tool_calls"]
            payload = json.dumps({"error": {"message": "loopback"}} if failing else completion).encode()
            try:
                self.send_response(500 if failing else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                if failing:
                    self.send_header("retry-after-ms", "1")
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                return None

        def log_message(self, message: str, *args: Any) -> None:
            return None

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            return None

    return Server(("127.0.0.1", 0), Endpoint)


def _attempts(seen: list[dict[str, Any]], client: OpenAI) -> int:
    """How many requests one failing call sent before the client gave up."""
    from openai import InternalServerError

    before = len(seen)
    try:
        chat(client, [{"role": "user", "content": FAILING_PROMPT}])
    except InternalServerError:
        pass
    return sum(item["body"]["messages"][-1]["content"] == FAILING_PROMPT for item in seen[before:])


def _timed_out(seen: list[dict[str, Any]], client: OpenAI) -> tuple[bool, float, int]:
    """Whether a call the endpoint answers too slowly ends in a timeout, after how long, and in how many requests."""
    import time

    from openai import APITimeoutError

    before = len(seen)
    started = time.monotonic()
    try:
        chat(client, [{"role": "user", "content": SLOW_PROMPT}])
        stopped = False
    except APITimeoutError:
        stopped = True
    elapsed = time.monotonic() - started
    return stopped, elapsed, sum(item["body"]["messages"][-1]["content"] == SLOW_PROMPT for item in seen[before:])


def _cli_checks() -> list[tuple[str, bool]]:
    """`aws_cli_credentials` against a stand-in `aws` program that answers, fails or hangs."""
    import os
    import tempfile
    from pathlib import Path

    from . import verify

    module = sys.modules[__name__]
    login = {"Version": 1, "AccessKeyId": "AKIDEXAMPLE", "SecretAccessKey": DOCUMENTED_SECRET}
    windows = os.name == "nt"
    path, limit = os.environ["PATH"], AWS_CLI_TIMEOUT_S
    with tempfile.TemporaryDirectory(prefix="llm-client-aws-") as folder:
        program = Path(folder) / ("aws.cmd" if windows else "aws")
        (Path(folder) / "login.json").write_text(json.dumps(login), encoding="utf-8")

        def install(batch: str, shell: str) -> None:
            program.write_text(f"@echo off\n{batch}\n" if windows else f"#!/bin/sh\ncd \"$(dirname \"$0\")\"\n{shell}\n")
            program.chmod(0o755)

        try:
            os.environ["PATH"] = folder + os.pathsep + path
            install('echo %*> "%~dp0arguments.txt"\ntype "%~dp0login.json"', 'echo "$@" > arguments.txt\ncat login.json')
            answered = aws_cli_credentials()
            arguments = (Path(folder) / "arguments.txt").read_text().split()
            install("echo no login here 1>&2\nexit /b 255", "echo no login here >&2\nexit 255")
            refused = verify.refuses(aws_cli_credentials, RuntimeError, "exported no credentials: no login here")
            install("ping -n 3 127.0.0.1 > nul", "sleep 2")
            module.AWS_CLI_TIMEOUT_S = 0.5
            stopped = verify.refuses(aws_cli_credentials, subprocess.TimeoutExpired, "timed out after 0.5 seconds")
            os.environ["PATH"] = str(Path(folder) / "empty")
            absent = verify.refuses(aws_cli_credentials, RuntimeError, "not on PATH")
        finally:
            os.environ["PATH"] = path
            module.AWS_CLI_TIMEOUT_S = limit
    print(f"  aws called with {arguments}")
    return [
        ("the login is read with `aws configure export-credentials --format process`",
         answered == login and arguments == ["configure", "export-credentials", "--format", "process"]),
        ("a CLI that exports nothing is refused with its own reason", refused),
        ("a CLI that hangs is stopped at the configured bound", stopped),
        ("a machine with no AWS CLI is told so", absent),
    ]


def _token_checks() -> list[tuple[str, bool]]:
    """The Bedrock token, signed from AWS's example credentials at a fixed time."""
    from urllib.parse import parse_qs, urlsplit

    moment = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    login = {"AccessKeyId": "AKIDEXAMPLE", "SecretAccessKey": DOCUMENTED_SECRET}
    token = signed_bearer_token(login, "us-east-1", moment, 3600)
    url = base64.b64decode(token.removeprefix(BEDROCK_TOKEN_PREFIX)).decode()
    query = {name: values[0] for name, values in parse_qs(urlsplit("https://" + url).query).items()}
    session = signed_bearer_token({**login, "SessionToken": "a/session+token="}, "us-east-1", moment, 3600)
    session_url = base64.b64decode(session.removeprefix(BEDROCK_TOKEN_PREFIX)).decode()
    session_query = {name: values[0] for name, values in parse_qs(urlsplit("https://" + session_url).query).items()}
    print(f"  bedrock token: {url.split('?')[0]} as {query.get('X-Amz-Credential')}, "
          f"valid {query.get('X-Amz-Expires')} s from {query.get('X-Amz-Date')}")
    return [
        ("the signing key matches the one AWS publishes for its example credentials",
         signing_key(DOCUMENTED_SECRET, "20150830", "us-east-1", "iam").hex() == DOCUMENTED_SIGNING_KEY),
        ("the Bedrock token is a presigned call that names its region, its start and its expiry",
         url.startswith(BEDROCK_TOKEN_HOST + "/?Action=CallWithBearerToken&") and url.endswith("&Version=1")
         and query.get("X-Amz-Credential") == "AKIDEXAMPLE/20261219/us-east-1/bedrock/aws4_request"
         and query.get("X-Amz-Date") == "20261219T120000Z" and query.get("X-Amz-Expires") == "3600"),
        ("the signature is the one botocore computes for the same request",
         query.get("X-Amz-Signature") == BOTOCORE_SIGNATURE),
        ("the secret key is not in the token", DOCUMENTED_SECRET not in url and quote(DOCUMENTED_SECRET, safe="") not in url),
        ("a temporary login's session token is signed into it",
         session_query.get("X-Amz-Security-Token") == "a/session+token="
         and session_query.get("X-Amz-Signature") == BOTOCORE_SESSION_SIGNATURE),
    ]


def _self_check() -> int:
    import threading

    from . import verify

    print("LLM CLIENT -- the real SDK client, sending to a loopback endpoint\n")
    module = sys.modules[__name__]
    seen: list[dict[str, Any]] = []
    server = _loopback(seen)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    saved = {name: getattr(config, name) for name in LOOPBACK_SETTINGS}
    minted, login = module.vertex_access_token, module.aws_cli_credentials
    try:
        config.PROVIDER, config.GEMINI_MODEL, config.MODEL = "vertex", "loopback", "google/loopback"
        config.API_BASE_URL = f"http://127.0.0.1:{server.server_address[1]}/v1"
        module.vertex_access_token = lambda: "loopback-token"
        client = make_client()
        bounds = (client.timeout, client.max_retries)
        response = chat(client, [{"role": "user", "content": "probe"}], tools=[PROBE_SPEC])
        with_tools = seen[-1]
        calls = parse_tool_calls(response.choices[0].message)
        chat(client, [{"role": "user", "content": "probe"}])
        without_tools = seen[-1]["body"]
        stray = chat(client, [{"role": "user", "content": STRAY_PROMPT}], tools=[PROBE_SPEC]).choices[0].message
        lost = chat(client, [{"role": "user", "content": LOST_PROMPT}], tools=[PROBE_SPEC]).choices[0].message
        declared_attempts = _attempts(seen, client)
        config.MODEL_TEMPERATURE, config.MODEL_TIMEOUT_S, config.MODEL_MAX_RETRIES = 0.35, 0.5, 0
        moved = make_client()
        moved_bounds = (moved.timeout, moved.max_retries)
        chat(moved, [{"role": "user", "content": "probe"}])
        moved_temperature = seen[-1]["body"].get("temperature")
        moved_attempts = _attempts(seen, moved)
        slow = _timed_out(seen, moved)
        config.PROVIDER, config.MODEL = "bedrock", "deepseek.loopback"
        config.BEDROCK_REGION, config.BEDROCK_TOKEN_LIFETIME_S = "eu-west-1", 900
        module.aws_cli_credentials = lambda: {"AccessKeyId": "AKIDEXAMPLE", "SecretAccessKey": DOCUMENTED_SECRET}
        chat(make_client(), [{"role": "user", "content": "probe"}])
        bedrock = seen[-1]
    finally:
        module.vertex_access_token, module.aws_cli_credentials = minted, login
        for name, value in saved.items():
            setattr(config, name, value)
        server.shutdown()
        server.server_close()
    body = with_tools["body"]
    minted_prefix = "Bearer " + BEDROCK_TOKEN_PREFIX
    bearer = str(bedrock["authorization"])
    bedrock_url = (
        base64.b64decode(bearer.removeprefix(minted_prefix)).decode() if bearer.startswith(minted_prefix) else ""
    )
    print(f"  text on a tool-call turn: {ascii(stray.content)}; on a turn with no parsed call: {ascii(lost.content)}")
    print(f"  request with tools: temperature {body.get('temperature')!r}, model {body.get('model')!r}, "
          f"tool_choice {body.get('tool_choice')!r}, path {with_tools['path']}")
    print(f"  client bounds: timeout {bounds[0]!r}, max_retries {bounds[1]!r}; a failing call sent "
          f"{declared_attempts} request(s), and {moved_attempts} with max_retries set to 0")
    print(f"  with temperature 0.35, a 0.5 s timeout and no retry: the request sent temperature "
          f"{moved_temperature!r}; a reply held back {SLOW_S} s timed out: {slow[0]}, after "
          f"{slow[1]:.2f} s, in {slow[2]} request(s)")
    checks = [
        ("every request carries the configured temperature",
         body.get("temperature") == config.MODEL_TEMPERATURE
         and without_tools.get("temperature") == config.MODEL_TEMPERATURE),
        ("the Vertex branch sends the token it minted",
         with_tools["authorization"] == "Bearer loopback-token"),
        ("the Bedrock branch sends a token signed from the CLI login, for the configured region and lifetime",
         bedrock["body"].get("model") == "deepseek.loopback"
         and "%2Feu-west-1%2Fbedrock%2F" in bedrock_url and "&X-Amz-Expires=900&" in bedrock_url),
        ("a stray DSML marker is taken off a tool-call turn, and the text and the call stay",
         stray.content == "I will list the layers." and len(parse_tool_calls(stray)) == 1),
        ("a marker on a turn with no parsed call is kept, so a lost tool call stays visible",
         lost.content == MARKED_TEXT and not parse_tool_calls(lost)),
        ("the request names the configured model, its tools, and tool_choice auto",
         body.get("model") == "google/loopback" and body.get("tool_choice") == "auto"
         and [item["function"]["name"] for item in body.get("tools") or []] == ["list_datasets"]
         and with_tools["path"].endswith("/chat/completions")),
        ("a request with no tools sends no tools and no tool_choice",
         "tools" not in without_tools and "tool_choice" not in without_tools),
        ("the temperature comes from config: a changed setting is what the next request sends",
         moved_temperature == 0.35),
        ("the client takes its timeout and retry bound from config, not from the SDK defaults",
         bounds == (config.MODEL_TIMEOUT_S, config.MODEL_MAX_RETRIES) and moved_bounds == (0.5, 0)),
        ("a reply slower than the configured timeout ends the call there, with no retry",
         slow[0] and slow[1] < SLOW_S and slow[2] == 1),
        ("a failing call is sent once plus the configured retries, and no more",
         declared_attempts == 1 + config.MODEL_MAX_RETRIES and moved_attempts == 1),
        ("a tool call the SDK parsed comes back with its arguments decoded",
         calls == [{"id": "call-loopback", "name": "list_datasets", "arguments": {"verbose": True}}]),
        ("the settings and the token source are put back",
         {name: getattr(config, name) for name in LOOPBACK_SETTINGS} == saved
         and module.vertex_access_token is minted and module.aws_cli_credentials is login),
    ]
    checks += _token_checks() + _cli_checks()
    checks += verify.discipline_checks(module)
    return verify.report(checks)


if __name__ == "__main__":
    raise SystemExit(_self_check() if "--check" in sys.argv[1:] else 2)
