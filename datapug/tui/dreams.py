"""Explicit review of future run receipts; no mount-time collection or provider work."""
from __future__ import annotations

import asyncio
import os
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from datapug.ai import client
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_profiles import PostgresRoute, postgres_route
from datapug.dreams import Card, DreamStore, Ticket, View
from datapug.schema_cache import physical_target

if TYPE_CHECKING:
    from .app import DataPugApp


@dataclass(frozen=True, repr=False)
class _Capture:
    source: object
    identity: tuple[str, ...]
    epoch: int
    ticket: Ticket
    route: PostgresRoute | None


class DreamInbox:
    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self.store = DreamStore(ide.session.storage_path.parent)
        self.epoch = 0

    def revoke(self) -> None:
        self.epoch += 1

    def _basis(self) -> tuple[str, ...]:
        ide = self.ide
        session = ide.session
        if ide._closing or ide._workspace_key != session.source_key():
            return ()
        native = physical_target(session.source)
        home = session.dbt_project_dir if session.dbt_enabled else ""
        if not home:
            return (ide._workspace_key, native, "native") if native else ()
        target = ide._destination_target
        if target is None:
            return ()
        return (ide._workspace_key, native, os.path.normcase(home), target.protection_key, target.profile_revision.hex())

    def _resolved(self) -> tuple[tuple[str, ...], PostgresRoute | None]:
        basis = self._basis()
        session = self.ide.session
        if not basis or not session.dbt_enabled or not session.dbt_project_dir:
            return basis, None
        try:
            project = DbtFiles(session.dbt_project_dir)
            target = session.dbt_target_settings(str(project.root)).resolve(project.root, project.config)
            if target is not None and target == self.ide._destination_target:
                route = postgres_route(target, os.environ)
                if route is not None:
                    return (*basis, route.host, route.port, route.database, route.user, route.schema, route.sslmode), route
        except (DbtError, OSError):
            pass
        return (), None

    def identity(self) -> tuple[str, ...]:
        return self._resolved()[0]

    def capture(self) -> _Capture | None:
        if not (self.store.data_dir / "dreams.json").exists():
            return None
        identity, route = self._resolved()
        if not identity:
            return None
        try:
            ticket = self.store.capture(identity)
        except (ValueError, OSError):
            return None  # Never relabel query execution on an independent store error.
        if ticket is not None:
            return _Capture(self.ide.session.source, identity, self.epoch, ticket, route)
        return None

    def _current(self, captured: _Capture | None) -> bool:
        return bool(captured and captured.source is self.ide.session.source and captured.epoch == self.epoch
                    and (captured.identity, captured.route) == self._resolved())

    def native(self, captured, source, outcomes) -> None:
        if self._current(captured) and source is captured.source:
            try:
                self.store.native(captured.ticket, ((r.sql, r.dialect, r.ms) for r in outcomes
                                  if r.ok and not r.error and r.sql and r.source == source.id and r.dialect == source.dialect))
            except (ValueError, OSError):
                self.ide.notify("Review receipts were not saved. Check the local inbox.", severity="warning")

    def dbt(self, captured, run, result) -> None:
        if (self._current(captured) and run.verb in {"test", "build"} and run.target is not None
                and run.target == self.ide._destination_target and run.root == Path(self.ide.session.dbt_project_dir)
                and result.invocation_id and captured.route is not None and result.invocation_route == captured.route):
            try:
                self.store.tests(captured.ticket, result.invocation_id,
                                 ((n.unique_id, n.status, n.test_revision) for n in result.nodes))
            except (ValueError, OSError):
                self.ide.notify("Review receipts were not saved. Check the local inbox.", severity="warning")

    def open(self) -> None:
        identity = self.identity()
        if not identity:
            self.ide._set_status("Review inbox needs a resolved, current workspace target. Refresh the destination first.")
            return
        self.ide.push_screen(DreamScreen(self, identity))


async def _explain(config: client.AIConfig, evidence: str, on_usage) -> str:
    messages = [{"role": "system", "content": "Explain only the reviewed observation in plain text. Separate evidence from "
                 "possible causes. This is not a verified repair, server workload profile, or proof of a slow plan. "
                 "Do not propose or perform changes."}, {"role": "user", "content": evidence}]

    async def no_tools(_name, _args):
        raise client.AIError("No tools are available for this explanation.")

    async with asyncio.timeout(config.timeout):
        async with aclosing(client.run_turn(replace(config, max_attempts=1), messages, [], no_tools,
                                            max_output_tokens=512, on_usage=on_usage)) as events:
            length = 0
            async for event in events:
                if event.kind == "text":
                    length += len(event.text)
                    if length > 8192:
                        raise client.AIError("Explanation too large.")
    if len(messages) != 3 or messages[-1].get("role") != "assistant":
        raise client.AIError("No complete explanation.")
    answer = messages[-1].get("content")
    if (not isinstance(answer, str) or not answer.strip() or len(answer) > 8192
            or any(not c.isprintable() and c not in "\t\r\n" for c in answer)):
        raise client.AIError("No complete explanation.")
    return answer


@dataclass(frozen=True)
class _Review:
    card: Card
    consent: str
    provider_revision: int
    config: client.AIConfig = field(repr=False)
    provider: str = ""


class DreamScreen(ModalScreen):
    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    DreamScreen { align: center middle; background: $background 65%; }
    DreamScreen > VerticalScroll { width: 88; max-width: 98%; height: auto; max-height: 95%;
        border: thick $primary; background: $surface; padding: 0 1; }
    DreamScreen Horizontal { height: auto; }
    DreamScreen Button { min-width: 0; margin-right: 1; }
    DreamScreen #dream-cards { height: auto; max-height: 8; }
    DreamScreen #dream-evidence, DreamScreen #dream-message { height: auto; }
    """

    def __init__(self, inbox: DreamInbox, identity: tuple[str, ...]) -> None:
        super().__init__()
        self.inbox, self.identity = inbox, identity
        self._scope_basis = inbox._basis()
        self.source, self.epoch = inbox.ide.session.source, inbox.epoch
        self.view = View()
        self.card: Card | None = None
        self._offset = 0
        self.review: _Review | None = None
        self._worker = None
        self._serial = 0
        self._stamp = ()

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static("Dreaming · local review inbox", markup=False)
            yield Static("", id="dream-status", markup=False)
            yield OptionList(id="dream-cards", markup=False)
            yield Static("", id="dream-evidence", markup=False)
            with Horizontal():
                yield Button("Earlier receipts", id="dream-earlier", compact=True)
                yield Button("Later receipts", id="dream-later", compact=True)
            with Horizontal():
                yield Button("Enable", id="dream-toggle", compact=True)
                yield Button("Dismiss card", id="dream-dismiss", compact=True)
                yield Button("Forget receipts", id="dream-forget", compact=True)
            with Horizontal():
                yield Button("Explain this card", id="dream-explain", compact=True)
                yield Button("Send reviewed evidence", id="dream-send", compact=True, variant="primary")
                yield Button("Close", id="dream-close", compact=True)
            yield Static("", id="dream-message", markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(self._reload)
        self.set_interval(0.5, self._guard_changes)

    def _scope_current(self) -> bool:
        return (self.is_mounted and self.app.screen is self and self.inbox.epoch == self.epoch
                and self.inbox.ide.session.source is self.source and self._scope_basis == self.inbox._basis())

    def _file_stamp(self) -> tuple:
        paths = [self.inbox.store.data_dir / "dreams.json"]
        target = self.inbox.ide._destination_target
        if self.inbox.ide.session.dbt_enabled and target:
            paths.extend((target.profiles_dir / "profiles.yml", Path(self.inbox.ide.session.dbt_project_dir) / "dbt_project.yml"))
        stamps = []
        for path in paths:
            try:
                stat = path.stat()
                stamps.append((stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
            except OSError:
                stamps.append(None)
        if self.inbox.ide.session.dbt_enabled and target:
            # Detect a redirected wizard output without opening profiles or rerunning dbt on the timer.
            stamps.append(tuple(os.environ.get("DBT_PG_" + k) for k in ("HOST", "PORT", "DATABASE", "USER", "SCHEMA", "SSLMODE")))
            stamps.append(tuple(bool(os.environ.get(k)) for k in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE")))
        return tuple(stamps)

    def _guard_changes(self) -> None:
        if not self.is_mounted or self.app.screen is not self:
            self._revoke()
            return
        stamp = self._file_stamp()
        if not self._scope_current() or self._stamp and stamp[1:] != self._stamp[1:]:
            self.action_close()
            return
        if self._stamp != stamp or (self.view.expires_at and self.view.expires_at <= self.inbox.store.now()):
            self._reload(check_target=False)
        elif self.review and self.review != self._review():
            self._revoke()
            self._message("Provider or evidence changed. Review again.")

    def _revoke(self) -> None:
        self._serial += 1
        self.review = None
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None
        if self.is_mounted:
            self.query_one("#dream-send").display = False
            self._message("")

    def _message(self, text: str) -> None:
        self.query_one("#dream-message", Static).update(text)

    def _reload(self, *, check_target: bool = True) -> None:
        self._revoke()
        self._stamp = self._file_stamp()
        error = ""
        try:
            if not self._scope_current() or check_target and self.identity != self.inbox.identity():
                raise ValueError("The target changed. Close the inbox and refresh the destination.")
            self.view = self.inbox.store.view(self.identity)
        except (ValueError, OSError):
            error = "Cannot review this target or its local inbox. Refresh the destination and check local storage."
            self.view = View()
        state = (f"Enabled · {self.view.receipt_count} retained receipt(s) · {len(self.view.cards)} open card(s)"
                 if self.view.enabled else "Off · Enable to collect only future user-started runs for this workspace and target.")
        self.query_one("#dream-status", Static).update(error or state + "\n30 days; at most 4,096 recent receipts. No automatic AI or queries.")
        toggle = self.query_one("#dream-toggle", Button)
        toggle.label = "Opt out & purge" if self.view.enabled else "Enable"
        toggle.disabled = bool(error)
        listing = self.query_one("#dream-cards", OptionList)
        listing.set_options(Option(card.title, id=card.fingerprint) for card in self.view.cards)
        listing.display = bool(self.view.cards)
        listing.highlighted = 0 if self.view.cards else None
        self._select(self.view.cards[0] if self.view.cards else None)

    @on(OptionList.OptionHighlighted, "#dream-cards")
    def _highlight(self, event: OptionList.OptionHighlighted) -> None:
        card = next((c for c in self.view.cards if c.fingerprint == event.option_id), None)
        if card != self.card:
            self._revoke()
            self._select(card)

    def _select(self, card: Card | None) -> None:
        self.card = card
        self._offset = max(0, len(card.receipts) - 8) if card else 0
        forget = self.query_one("#dream-forget", Button)
        forget.display = bool(self.view.receipt_count)
        forget.label = "Forget receipts" if card else "Forget all receipts"
        for name in ("dismiss", "explain"):
            self.query_one("#dream-" + name).display = bool(card)
        self._receipts()

    def _receipts(self) -> None:
        rows = self.card.receipts if self.card else ()
        start = self._offset
        self.query_one("#dream-earlier").display = start > 0
        self.query_one("#dream-later").display = start + 8 < len(rows)
        lines = [f"Linked receipts {start + 1}–{min(start + 8, len(rows))} of {len(rows)} (UTC)"] if rows else []
        for row in rows[start:start + 8]:
            when = datetime.fromtimestamp(row.at / 1e6, UTC).strftime("%Y-%m-%d %H:%M:%S")
            result = (f"{row.client_us / 1000:,.1f} ms client" if row.outcome == "statement" else
                      f"{row.outcome} · revision {row.revision[:12]}")
            lines.append(f"{when} · run {row.invocation[:12]} · #{row.receipt[:12]} · {result}")
        self.query_one("#dream-evidence", Static).update("\n".join(lines))

    def _review(self) -> _Review | None:
        session = self.inbox.ide.session
        if not self.card or session.ai_credentials_missing or not self._scope_current():
            return None
        return _Review(self.card, self.view.generation, session.ai_provider_revision,
                       session.ai_config, session.active_ai_provider)

    def _valid_review(self, review) -> bool:
        if not review or review != self._review() or self.identity != self.inbox.identity():
            return False
        try:
            current = self.inbox.store.view(self.identity)
        except (OSError, ValueError):
            return False
        return review.consent == current.generation and review.card in current.cards

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        name = event.button.id
        if name == "dream-close" or not self._scope_current() or self.identity != self.inbox.identity():
            self.action_close()
            return
        try:
            if name == "dream-toggle":
                if self.view.enabled:
                    self.inbox.store.disable(self.identity)
                else:
                    self.inbox.store.enable(self.identity)
                self._reload()
            elif self.card and name in {"dream-dismiss", "dream-forget"}:
                self.inbox.store.review(self.identity, self.card, forget=name == "dream-forget")
                self._reload()
            elif name == "dream-forget" and self.view.receipt_count:
                self.inbox.store.forget_all(self.identity, self.view.generation)
                self._reload()
            elif self.card and name in {"dream-earlier", "dream-later"}:
                self._offset = max(0, min(len(self.card.receipts) - 8, self._offset + (8 if name == "dream-later" else -8)))
                self._receipts()
            elif name == "dream-explain":
                self._preview()
            elif name == "dream-send":
                self._send()
        except (OSError, ValueError):
            self._reload()
            self._message("The local inbox changed or could not be saved. Review it again.")

    def _preview(self) -> None:
        self._revoke()
        review = self._review()
        if review is None or not self._valid_review(review):
            self._message("Evidence or provider unavailable. Review this target and the AI settings.")
            return
        try:
            review.config.validate()
        except ValueError:
            self._message("Configure an AI provider before explaining a card.")
            return
        self.review = review
        self._message(f"To configured provider · model {review.config.model}\nOnly this evidence will be shared:\n"
                      + review.card.reviewed_evidence())
        self.query_one("#dream-send").display = True

    def _send(self) -> None:
        review, serial = self.review, self._serial
        if self._worker is not None or review is None or not self._valid_review(review):
            self._reload()
            return
        self.query_one("#dream-send").display = False
        self._message("Requesting explanation…")

        async def request():
            def current():
                return self._serial == serial and self._valid_review(review)
            try:
                if current():
                    total = None

                    def usage(event, counts):
                        nonlocal total
                        if event == "usage" and counts is not None:
                            total = counts.total_tokens

                    answer = await _explain(review.config, review.card.reviewed_evidence(), usage)
                    if current():
                        tokens = "usage not reported" if total is None else f"{total} tokens reported"
                        self._message(f"Provider explanation (unverified; {tokens})\n" + answer)
                    elif self._serial == serial and self.is_mounted:
                        self._reload()
            except Exception:
                if current():
                    self._message("Explanation unavailable. No evidence was changed.")
            finally:
                if self._serial == serial:
                    self._worker = None
        self._worker = self.run_worker(request, name="Explain reviewed card", exit_on_error=False)

    def action_close(self) -> None:
        self._revoke()
        self.dismiss(None)

    def on_unmount(self) -> None:
        # Children can already be unmounted here.
        self._serial += 1
        self.review = None
        if self._worker is not None:
            self._worker.cancel()
