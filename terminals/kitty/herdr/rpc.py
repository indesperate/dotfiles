from __future__ import annotations

import importlib
import json
import subprocess
from typing import Any


class HerdrRPCError(RuntimeError):
    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        self.kind = kind
        super().__init__(f"{message} ({hint})" if hint else message)


def find_hc_binary() -> str:
    which = importlib.import_module("kitty.utils").which
    for name in ("hc", "herdr-core"):
        if found := which(name):
            return str(found)
    raise FileNotFoundError(
        "Could not find `hc` or `herdr-core` in PATH or ~/.local/bin"
    )


class HerdrClient:
    DEFAULT_TIMEOUT = 8.0

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": method,
                    "params": params or {},
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        proc = subprocess.run(
            [find_hc_binary(), "connect"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=self.DEFAULT_TIMEOUT,
            check=False,
        )
        if not proc.stdout:
            err = proc.stderr.strip() or f"exit status {proc.returncode}"
            raise RuntimeError(f"hc connect failed for {method}: {err}")
        resp = json.loads(proc.stdout)
        if "error" in resp:
            err = resp["error"]
            data = err.get("data") or {}
            raise HerdrRPCError(
                kind=str(data.get("kind", "")),
                message=str(err.get("message", "unknown RPC error")),
                hint=str(data.get("hint", "")),
            )
        return resp.get("result")

    def terminal_list(self, *, include_finished: bool = False) -> dict[str, Any]:
        return self.call("terminal.list", {"all": include_finished})

    def terminals_by_addr(
        self,
        listing: dict[str, Any] | None = None,
        *,
        include_finished: bool = False,
    ) -> dict[str, dict[str, Any]]:
        data = (
            self.terminal_list(include_finished=include_finished)
            if listing is None
            else listing
        )
        return {str(t["address"]): t for t in data.get("terminals", [])}

    def terminal_get(self, terminal: str) -> dict[str, Any]:
        return self.call("terminal.get", {"terminal": terminal})

    def terminal_label(self, terminal: str, labels: dict[str, str]) -> dict[str, Any]:
        return self.call("terminal.label", {"terminal": terminal, "labels": labels})

    def terminal_run(
        self,
        *,
        argv: list[str] | None = None,
        line: str | None = None,
        cwd: str | None = None,
        on: str | None = None,
        labels: dict[str, str] | None = None,
        size: tuple[int, int] | None = None,
        keep: bool = False,
        rm: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "terminal.run",
            {
                "no_parent": True,
                "keep": keep,
                "rm": rm,
                "on": on,
                "argv": argv or [],
                "line": line,
                "cwd": cwd,
                "env": {},
                "labels": labels or {},
                "size": {"cols": size[0], "rows": size[1]} if size else None,
            },
        )

    def terminal_kill(self, terminal: str, *, remove: bool = False) -> bool:
        try:
            res = self.call("terminal.kill", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind == "not_found":
                return "was removed" in str(err)
            raise
        if remove and res.get("state") == "finished":
            self.terminal_rm(terminal)
        return True

    def terminal_rm(self, terminal: str) -> None:
        try:
            self.call("terminal.rm", {"terminal": terminal})
        except HerdrRPCError as err:
            if err.kind not in ("not_found", "live"):
                raise

    def machine_connect(self, machine: str) -> dict[str, Any]:
        return self.call("machine.connect", {"machine": machine}) or {}

    def machine_rm(self, machine: str) -> None:
        self.call("machine.rm", {"machine": machine})

    def doc_get(self, name: str, *, on: str | None = None) -> dict[str, Any]:
        return self.call("doc.get", {"name": name, "on": on})

    def doc_set(
        self, name: str, value: Any, version: int, *, on: str | None = None
    ) -> dict[str, Any]:
        return self.call(
            "doc.set",
            {"name": name, "value": value, "version": version, "on": on},
        )
