import json
import os
import subprocess
import sys

from conftest import SRC, run_cli


def test_capabilities_json(home):
    result = run_cli("capabilities", "--json", home=home)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["manim"]
    assert "webm" in data["formats"]
    assert data["fonts"]["default"]


def test_docs_mentions_schema(home):
    result = run_cli("docs", home=home)
    assert result.returncode == 0
    assert "clip spec" in result.stdout
    assert "morph" in result.stdout


def test_init_list_info(home):
    assert run_cli("init", "demo", "--json", home=home).returncode == 0
    listed = run_cli("list", "--json", home=home)
    assert listed.returncode == 0
    names = [item["name"] for item in json.loads(listed.stdout)]
    assert names == ["demo"]

    info = run_cli("info", "demo", "--json", home=home)
    assert info.returncode == 0
    payload = json.loads(info.stdout)
    assert payload["canvas"] == {"width": 1080, "height": 720, "fps": 30}
    assert payload["next_clip"] == "0001"


def test_invalid_spec_exit_code(home, tmp_path):
    run_cli("init", "demo", home=home)
    spec_path = tmp_path / "bad.json"
    spec_path.write_text(json.dumps({"objects": [{"id": "x", "type": "text"}]}),
                         encoding="utf-8")
    result = run_cli("add", "demo", "--spec", str(spec_path), home=home)
    assert result.returncode == 2
    assert "text must be a non-empty string" in result.stderr


def _same_path(a, b):
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(
        os.path.realpath(str(b))
    )


def test_mcp_config_describes_launch(home):
    """`kviz mcp-config` must describe a *spawnable* server, not just echo paths."""
    result = run_cli("mcp-config", home=home)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)

    server = data["server"]
    assert server["name"] == "kviz"
    assert server["transport"] == "stdio"
    # whatever the launcher (console script or `<python> -m kviz.cli`), the last
    # argument has to be the subcommand that actually starts the server
    assert server["args"][-1] == "mcp"
    assert os.path.isfile(server["command"]), server["command"]
    # a cwd that does not exist is a hard spawn failure on the host side
    assert os.path.isdir(server["cwd"]), server["cwd"]
    assert _same_path(server["cwd"], home)
    assert _same_path(server["env"]["KVIZ_HOME"], server["cwd"])
    assert server["recommended_tool_timeout_s"] >= 600
    assert isinstance(server["tool_count"], int) and server["tool_count"] > 0
    assert isinstance(data["notes"], list)


def test_mcp_config_rejects_unusable_home(tmp_path):
    """KVIZ_HOME 不可用时要按"用户输入问题"退出（2），而不是渲染错误（3）。"""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    result = run_cli("mcp-config", home=blocker)
    assert result.returncode == 2
    assert "KVIZ_HOME" in result.stderr


def _mcp_call(proc, message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line)


def test_mcp_handshake_and_resources(home):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    env["KVIZ_HOME"] = str(home)
    proc = subprocess.Popen(
        [sys.executable, "-m", "kviz.cli", "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", env=env, cwd=str(SRC.parent),
    )
    try:
        init = _mcp_call(proc, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "pytest", "version": "0"}},
        })
        assert init["result"]["serverInfo"]["name"] == "kviz"

        tools = _mcp_call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in tools["result"]["tools"]]
        assert {"kviz_create_session", "kviz_add_clip", "kviz_preview"} <= set(names)
        # mcp-config advertises the tool count so hosts can detect a partially
        # mounted server; keep the advertised number honest here.
        from kviz.mcpconfig import MCP_TOOL_COUNT

        assert len(names) == MCP_TOOL_COUNT

        docs = _mcp_call(proc, {
            "jsonrpc": "2.0", "id": 3, "method": "resources/read",
            "params": {"uri": "kviz://docs/dsl"},
        })
        assert "clip spec" in docs["result"]["contents"][0]["text"]
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=10)
