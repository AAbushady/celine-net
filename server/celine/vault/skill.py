"""The agent's vault tools (guide skills/guides/vault.md): get, set and rotate an entry, and
keep its 2FA key (set_code). It never sees a password: a form gets the placeholder
vault:<name>/password, which its browser fills in (skills/browser.py), and a script reads
~/.vault/<name>/password, a file in its home written through the shellbox's PUT /file
(box_files.py). A 2FA code field gets vault:<name>/code the same way.

The file for a script, a new password and a read token are high-risk: they wait for the
user's tap (celine/approvals.py) and need its reason (`why`). A new entry, the list, the
placeholder and a push's access token do not ask.

get and rotate take any name an entry has, as the user named it by hand too (vault.pick);
set makes simple lowercase names (NAME).
"""
from __future__ import annotations

import json
import re
from typing import Annotated

import httpx

from .. import box_files, shellbox
from ..settings import features
from ..settings.vault import account
from ..skills import ToolContext, ToolResult, guide, tool, described
from .. import vault
from .. import approvals
from . import VaultError, missing, reason

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
NAME_RULE = ("A new vault name is lowercase letters, digits, ., - or _, like example-shop: the "
             "site or the account it is for.")


def step(name: str, which: str = "password") -> str:
    """The browser step that types the entry, ready to copy."""
    return json.dumps({"do": "type", "target": "<field id>", "text": f"vault:{name}/{which}"},
                      ensure_ascii=False)


def _twins(it: dict, others: list[str]) -> list[str]:
    """The line that says which entry it got when others differ from it only by case."""
    if not others:
        return []
    verb = "differs" if len(others) == 1 else "differ"
    return [f"This is {it['name']}; {' and '.join(others)} {verb} from it only by case."]


def _folder(name: str) -> bool:
    """The name works as a folder of ~/.vault: a / in it makes a folder in a folder; an
    empty part, . or .. would put the file somewhere else."""
    return all(part not in ("", ".", "..") for part in name.split("/"))


def _url(it: dict) -> str:
    uris = (it.get("login") or {}).get("uris") or []
    return (uris[0].get("uri") or "") if uris else ""


class VaultSkill:
    name = "vault"
    guide = guide("vault")
    description = described()
    error = "{{username}} has not set up the vault yet (Settings, Vault)."

    app = None      # the running app (core/services.py), from skills.build

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def status(self) -> str:
        return "up" if account(self.cfg) else "down"

    def _refused(self, e: VaultError) -> ToolResult:
        return ToolResult(content=f"Nothing was done: {reason(e)}. Tell {self.cfg.user}.",
                          is_error=True, display={"refused": True})

    @staticmethod
    def _bad(text: str) -> ToolResult:
        return ToolResult(content=text, is_error=True, display={"refused": True})

    async def _ask(self, ctx: ToolContext, action: str, facts: list[tuple[str, str]],
                   why: str) -> ToolResult | None:
        """The user's tap (celine/approvals.py): None when approved, else the result."""
        no = await self.app.approvals.ask("vault", ctx.conversation_id, action, facts=facts,
                                          why=why, call=ctx.tool_call_id or None)
        return None if no is None else self._bad(no)

    def _who(self, it: dict) -> str:
        user = (it.get("login") or {}).get("username") or "no user name"
        url = _url(it)
        return f"{it['name']}: {user}" + (f", {url}" if url else "")

    @tool(read_only=False, destructive=False, open_world=True)
    async def get(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The entry. Leave it out for the list of every entry."] = "",
        shell: Annotated[bool, "Also write the password to ~/.vault/<name>/password in "
                               "your shellbox, for a script. High risk: waits for the "
                               "user's tap and needs why."] = False,
        why: Annotated[str, "With shell: why you need the password in your shellbox, one "
                            "real sentence the user can judge (which script, what for)."] = "",
    ) -> ToolResult:
        """An entry of your vault: its user name and the browser step that types its
        password into a form. Without a name, every entry: name, user name, address.
        Example: vault__get(name="example-shop")."""
        try:
            if not name:
                items = await self.app.vault.items()
                lines = [self._who(it) for it in sorted(items, key=lambda i: i["name"])]
                return ToolResult(content="\n".join(lines) if lines else
                                  "The vault is empty. vault__set(name) makes an entry.",
                                  display={"entries": len(lines)})
            it, others = await self.app.vault.entry(name)
        except VaultError as e:
            return self._refused(e)
        if it is None:
            return self._bad(missing(name))
        name = it["name"]
        lines = [self._who(it), *_twins(it, others), f"Into a password field: {step(name)}"]
        if it.get("passwordHistory"):
            lines.append(f"The one before the last rotate: {step(name, 'previous')}")
        if (it.get("login") or {}).get("totp"):
            lines.append(f"Into a 2FA code field: {step(name, 'code')}")
        if shell:
            if not (it.get("login") or {}).get("password"):
                return self._bad(f"{name} has no password the vault lets you read: in a "
                                 f"shared collection that hides passwords, members get "
                                 f"none. {self.cfg.user} sets the collection to Edit items "
                                 f"(not hiding passwords) in Vaultwarden. Nothing was asked.")
            if not _folder(name):
                return self._bad(f"{name} cannot be a folder in ~/.vault; the file was not "
                                 f"written. A form takes it as {step(name)}")
            box = "off" if not features.on(self.cfg, "shellbox") else \
                "not set up" if not shellbox.url(self.cfg) else ""
            if box:         # nothing to ask for: the file cannot be written
                return self._bad(f"The shellbox is {box}, so the file was not written and "
                                 f"nothing was asked.")
            if no := await self._ask(ctx, approvals.SHELL.format(entry=name),
                                     [("Entry", name), ("File", f"~/.vault/{name}/password"),
                                      ("Sites", ", ".join(vault.origins(it)) or "None")],
                                     why):
                return no
            secret = ((it.get("login") or {}).get("password") or "").encode()
            try:
                put = await box_files.put(self.cfg, secret, f".vault/{name}/password")
            except httpx.HTTPError:
                return self._bad("The shellbox is not reachable; the file was not written.")
            except RuntimeError as e:
                return self._bad(f"The shellbox did not write the file: {e}")
            # the box's own count of what it wrote, read back (the size is never shown)
            if put.get("bytes") != len(secret):
                return self._bad(f"The shellbox wrote ~/.vault/{name}/password short: a "
                                 f"script would read part of the password.")
            lines.append(f"For a script: ~/.vault/{name}/password (written whole)")
        return ToolResult(content="\n".join(lines), display={"entry": name})

    @tool(read_only=False, destructive=False, open_world=True)
    async def set(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The new entry's name: the site or the account, like "
                             "example-shop."],
        username: Annotated[str, "The user name or the email address of the account."] = "",
        url: Annotated[str, "The site's address."] = "",
        notes: Annotated[str, "Anything else to keep with it. Never a password."] = "",
    ) -> ToolResult:
        """Make a vault entry with a new 24-character password; you never see it.
        Returns: the browser step that types it into a form.
        Example: vault__set(name="example-shop", username="celine@example.com",
        url="https://example-shop.com")."""
        if not NAME.match(name):
            return self._bad(NAME_RULE)
        try:
            it, _ = await self.app.vault.entry(name)
            if it is not None:
                return self._bad(f"{it['name']} exists: vault__rotate(name) changes it.")
            it = await self.app.vault.make(name, username.strip(), url.strip(), notes.strip())
        except VaultError as e:
            return self._refused(e)
        return ToolResult(content="\n".join([f"Made {self._who(it)}",
                                             f"Into a password field: {step(name)}"]),
                          display={"entry": name})

    @tool(read_only=False, destructive=False, open_world=True,
          secrets=("key", "recovery_codes"))
    async def set_code(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The entry of the account that turns on 2FA."],
        key: Annotated[str, "The setup key the site shows beside its QR code (letters and "
                            "digits, spaces are fine), or its otpauth:// address. Empty "
                            "keeps the key the entry has: the vault hides it from you once "
                            "kept, so recovery codes go in a call of their own."] = "",
        recovery_codes: Annotated[str, "The recovery codes the site gives, as it shows them. "
                                       "Empty keeps the ones the entry has."] = "",
    ) -> ToolResult:
        """Keep a site's 2FA key in a vault entry, and its recovery codes; your browser
        then types the current code like a password. Returns: the step for the code field.
        Example: vault__set_code(name="example-shop", key="JBSW Y3DP EHPK 3PXP"), then
        vault__set_code(name="example-shop", recovery_codes="...")."""
        key = key.strip()
        if key and not key.strip("*"):
            key = ""                # the hidden key as it reads it: the one the entry has
        if key:
            try:
                vault.totp(key)
            except ValueError:
                return self._bad("That is not a 2FA setup key: the site shows it as letters A "
                                 "to Z and digits 2 to 7, or as an otpauth:// address. Recovery "
                                 "codes for an entry that has its key go without key.")
        elif not recovery_codes.strip():
            return self._bad("Give the setup key, the recovery codes, or both.")
        try:
            it, others = await self.app.vault.entry(name)
            if it is None:
                return self._bad(missing(name))
            if not key and not (it.get("login") or {}).get("totp"):
                return self._bad(f"{it['name']} has no 2FA key yet: give the setup key the site "
                                 f"shows.")
            await self.app.vault.keep_code(it, key, recovery_codes.strip())
        except VaultError as e:
            return self._refused(e)
        name = it["name"]
        return ToolResult(content="\n".join([
            f"{name} keeps its 2FA key" + (" and its recovery codes." if recovery_codes.strip()
                                           else "."),
            *_twins(it, others),
            f"Into a 2FA code field: {step(name, 'code')}"]), display={"entry": name})

    @tool(read_only=False, destructive=False, open_world=True, secrets=("token",))
    async def set_token(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The entry of the account the token is for, its site the one "
                             "you push to or read (github)."],
        token: Annotated[str, "The access token the site showed you once."],
        read: Annotated[bool, "A read-only token for github-read (GitHub's API), kept "
                              "apart from the one a push gets. Waits for {{username}}'s "
                              "tap and needs `why`."] = False,
        why: Annotated[str, "With read: what you read with it, one real sentence "
                            "{{username}} can judge."] = "",
    ) -> ToolResult:
        """Keep a site's access token (a GitHub personal access token) in a vault entry.
        It never goes into your shellbox's files: a git push you run with shell__run to
        that entry's site gets it for that one run, once Bastet read the push. With
        read=true it is a read-only token for github-read instead: once {{username}}
        approves, a github-read you run with shell__run gets it for that one run.
        Example: vault__set_token(name="example-forge", token="...")."""
        token = token.strip()
        if len(token) < 20 or any(c.isspace() for c in token):
            return self._bad("That is not an access token: one piece of 20 characters or "
                             "more, as the site showed it.")
        try:
            it, others = await self.app.vault.entry(name)
            if it is None:
                return self._bad(missing(name))
            sites = ", ".join(vault.origins(it)) or "no site yet"
            if read:
                asked = await self._ask(ctx, approvals.READ.format(entry=it["name"]),
                                        [("Entry", it["name"]), ("Sites", sites)], why)
                if asked is not None:
                    return asked
            await self.app.vault.keep_token(it, token, vault.READ_TOKEN if read else vault.TOKEN)
        except VaultError as e:
            return self._refused(e)
        said = (f"{it['name']} keeps its read token. A github-read you run with shell__run "
                f"gets it for that run, never a file." if read else
                f"{it['name']} keeps its access token. A push to {sites} from shell__run gets "
                f"it, never a file.")
        return ToolResult(content="\n".join([said, *_twins(it, others)]),
                          display={"entry": it["name"]})

    @tool(read_only=False, destructive=True, open_world=True)
    async def rotate(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The entry whose password changes."],
        why: Annotated[str, "Why it changes, one real sentence the user can judge (it "
                            "leaked, the site asks for it). High risk: waits for the "
                            "user's tap."] = "",
    ) -> ToolResult:
        """Give a vault entry a new password; the old one stays in the entry as its
        previous one. Returns: the steps for a change-password form, the old one and
        the new one."""
        try:
            it, others = await self.app.vault.entry(name)
            if it is None:
                return self._bad(missing(name))
            if no := await self._ask(ctx, approvals.ROTATE.format(entry=it["name"]), [
                    ("Entry", it["name"]),
                    ("Sites", ", ".join(vault.origins(it)) or "None")], why):
                return no
            got = await self.app.vault.rotate(it)
        except VaultError as e:
            return self._refused(e)
        name = it["name"]
        # the entry as the vault holds it now, read back (its passwords are compared, never
        # shown): a new password, and the one before kept as its previous
        old = (it.get("login") or {}).get("password")
        new = (got.get("login") or {}).get("password")
        history = got.get("passwordHistory") or []
        if not new or new == old:
            return self._bad(f"{name} was asked for a new password, and the vault holds the "
                             f"old one still.")
        kept = not old or (history and history[0].get("password") == old)
        return ToolResult(content="\n".join([
            f"{name} has a new password, as the vault holds it now" +
            ("." if kept else ", and the vault kept no copy of the old one."),
            *_twins(it, others),
            f"The old one: {step(name, 'previous')}",
            f"The new one: {step(name)}",
            f"A script reads the new one once "
            f"vault__get(name={json.dumps(name, ensure_ascii=False)}, shell=true) wrote it."]),
            display={"entry": name})
