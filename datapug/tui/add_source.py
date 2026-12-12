"""Connect native PostgreSQL, Cloudflare D1 or one local Parquet file.

The form owns its test connection until it is accepted, invalidated or canceled.
Only Add, Connect or Save and reconnect can transfer ownership to a workspace.
"""
from __future__ import annotations

import asyncio
from uuid import uuid4

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static

from datapug.credentials import CredentialError
from datapug.engine import DataSource, EngineError
from datapug.sql import relation_name
from .connection import CONNECTION_TIMEOUT, ConnectionStatus, build_connection, build_saved_source, release_source
from .session import ConnectionEditError


_PAGILA_COLUMNS = ((relation_name("public", "film"), "film_id"), (relation_name("public", "rental"), "rental_id"))


class AddSourceModal(ModalScreen):
    """An asynchronous connection form; cancellation never remembers credentials."""

    BINDINGS = [Binding("escape,f8", "cancel", "Cancel connection")]
    CONNECTION_TIMEOUT = CONNECTION_TIMEOUT

    def __init__(self, session, *, profile: dict | None = None, backend: str | None = None,
                 initial_backend: str | None = None, templates: dict[str, dict] | None = None,
                 edit: bool = False, pagila: bool = False,
                 fixed_target: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.session = session
        if pagila and (backend not in (None, "postgres") or profile is not None or templates or edit):
            raise ValueError("The Pagila preset requires a new PostgreSQL connection.")
        self._pagila = pagila
        self._initial_profile = dict(profile) if profile else None
        self._fixed_target = fixed_target
        if fixed_target:
            if profile is None:
                raise ValueError("A saved connection is required.")
            backend = self._backend_for(profile)
        self._backend = "postgres" if pagila else backend
        self._initial_backend = initial_backend
        self._templates = templates or {}
        self._edit = edit
        if edit and not self._templates:
            raise ValueError("No configured connection to edit.")
        self._profile_available = True
        self._template_key = next(iter(self._templates), "")
        if self._templates and (active := session.source_key()) in self._templates:
            self._template_key = active
        self._shown_backend = ""
        self._remember_choices: dict[str, bool] = {}
        self._clone_id = uuid4().hex if self._templates and not edit else ""
        self._profile_identities: dict[str, dict[str, str]] = {}
        self._offer_profiles = not (self._templates or pagila or fixed_target)
        self._postgres_profiles = list(session.postgres_profiles) if self._offer_profiles else []
        self._d1_profiles = list(session.d1_profiles) if self._offer_profiles else []
        self._built: tuple[tuple[str, ...], DataSource] | None = None
        self._worker = None
        self._generation = 0
        self._connection_form_closed = False
        self._busy = False
        self._busy_focus = None
        self._observed_fields: tuple[str, ...] = ()
        self._reconnect_fields: tuple[str, ...] | None = None
        self._credentials_missing = False

    def compose(self) -> ComposeResult:
        from .settings import binding_tooltip

        with VerticalScroll(id="add-source"):
            if self._edit:
                title = "Edit connection"
                note = ("Save and reconnect replaces the selected workspace's connection. Test and Cancel save "
                        "nothing. Remember stores credentials in your system keyring; uncheck it for this session only.")
            elif self._templates:
                title = "Clone connection"
                note = ("Copy connection settings into a new workspace. Passwords, tokens and query pages are "
                        "not copied. Edit the fields, then Add to connect.")
            elif self._pagila:
                title = "Connect to Pagila"
                note = ("Start the documented Docker PostgreSQL service and import Pagila first. "
                        "Enter your Docker database password below. DataPug does not create or import the database.")
            else:
                title = "Connect saved data source" if self._initial_profile else "Add a data source"
                note = ("Connect PostgreSQL, Cloudflare D1 or one local Parquet file. Remember stores credentials "
                        "in your system keyring; uncheck it for this session only. Test and Cancel save nothing. "
                        "Workspace query text is local plaintext.")
            yield Label(title, id="add-source-title")
            yield Static(note, id="add-source-note", markup=False)
            if self._templates:
                yield Label("Workspace to edit" if self._edit else "Copy settings from workspace", classes="field-label")
                yield Select([(Content(self._template_label(p)), key) for key, p in self._templates.items()],
                             value=self._template_key, allow_blank=False, id="source-template")
            yield Label("Source type", classes="field-label")
            initial = self._templates.get(self._template_key) or self._initial_profile or {}
            backend = self._backend or self._initial_backend or self._backend_for(initial)
            yield Select([("PostgreSQL", "postgres"), ("Local Parquet · DuckDB", "parquet"),
                          ("Cloudflare D1", "d1")], value=backend,
                         allow_blank=False, disabled=self._backend is not None or bool(self._templates), id="source-backend")
            with Vertical(id="parquet-fields"):
                yield Static("Open one existing local .parquet or .pq file without copying or changing it. "
                             "Query it with SELECT * FROM data LIMIT 50.", markup=False)
                yield Label("Parquet file path", classes="field-label")
                yield Input(placeholder="existing local .parquet or .pq path", id="parquet-path")
            with Vertical(id="postgres-fields"):
                yield Static("Queries run natively with your role's permissions, including writes and transactions. "
                             "Use a restricted role when appropriate. For remote servers, verify-full checks the "
                             "TLS certificate and hostname.", id="postgres-setup-help", markup=False)
                if self._offer_profiles:
                    yield Label("Saved PostgreSQL connection", classes="field-label")
                    yield Select([(f"{profile['display']} · {profile['database']}", index)
                                  for index, profile in enumerate(self._postgres_profiles)],
                                 prompt="New connection", id="postgres-profile")
                defaults = ({"host": "127.0.0.1", "port": "55434", "database": "pagila", "user": "datapug"}
                            if self._pagila else {"host": "localhost", "port": "5432"})
                for name, label in (("host", "Host"), ("port", "Port"), ("database", "Database"),
                                    ("user", "User"), ("password", "Password"), ("schema", "Schema")):
                    default = "public" if name == "schema" else defaults.get(name, "")
                    yield Label(label, classes="field-label")
                    yield Input(default, password=name == "password", type="integer" if name == "port" else "text",
                                id=f"postgres-{name}")
                yield Label("TLS / SSL mode", classes="field-label")
                yield Select([(mode, mode) for mode in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")],
                             value="disable" if self._pagila else "prefer", allow_blank=False, id="postgres-sslmode")
            with Vertical(id="d1-fields"):
                yield Static("Cloudflare D1 runs native SQLite with your token's permissions. "
                             "Session transactions, temporary tables and LATERAL are not supported. "
                             "Cancellation cannot guarantee remote rollback.", markup=False)
                if self._offer_profiles:
                    yield Label("Saved Cloudflare D1 connection", classes="field-label")
                    yield Select([(f"{profile['display']} · {profile['database']}", index)
                                  for index, profile in enumerate(self._d1_profiles)],
                                 prompt="New connection", id="d1-profile")
                yield Label("Cloudflare account ID", classes="field-label")
                yield Input(placeholder="32-character account ID", id="d1-account")
                yield Label("Database name or UUID", classes="field-label")
                yield Input(placeholder="database name or UUID", id="d1-database")
                yield Label("API token", classes="field-label")
                yield Input(password=True, id="d1-token")
            yield Label("Display name", classes="field-label")
            yield Input("Pagila" if self._pagila else "", placeholder="optional source label", id="display-name")
            yield Checkbox("Remember credentials in system keyring", value=self._offer_profiles, id="remember-credentials")
            yield Static(self.session.credential_warning, markup=False)
            yield Static("", id="add-source-message", markup=False)
            with Horizontal(id="add-source-buttons"):
                yield Button("Test connection", id="test")
                accept = "Save and reconnect" if self._edit else "Connect" if self._initial_profile else "Add"
                yield Button(accept, variant="primary", id="add")
                yield Button("Cancel", id="cancel", tooltip=binding_tooltip(self.BINDINGS, "cancel"))
        progress = ConnectionStatus(id="source-connection-progress")
        progress.display = False
        yield progress

    def on_mount(self) -> None:
        from .settings import binding_tooltip

        self.query_one(ConnectionStatus).query_one(Button).tooltip = binding_tooltip(self.BINDINGS, "cancel")
        if self._templates:
            self._load_template(self._template_key)
        elif self._initial_profile:
            with self.prevent(Input.Changed, Select.Changed, Checkbox.Changed):
                self._fill_profile(self._initial_profile)
            self._reconnect_fields = None if self._credentials_missing else self._fields()
            if self._fixed_target:
                for field in self.query(Input).results(Input):
                    if not field.password:
                        field.disabled = True
                self.query_one("#postgres-sslmode", Select).disabled = True
        self._show_backend(focus=not (self._templates or self._fixed_target))
        if self._templates:
            self.query_one("#source-template", Select).focus()
        elif self._fixed_target:
            self.query_one("#add", Button).focus()
        self._observed_fields = self._fields()
        if self._credentials_missing:
            self._missing_credentials_message()
            if not self._edit:
                d1 = self.query_one("#source-backend", Select).value == "d1"
                self.query_one("#d1-token" if d1 else "#postgres-password", Input).focus()

    def _missing_credentials_message(self) -> None:
        d1 = self.query_one("#source-backend", Select).value == "d1"
        field = "token" if d1 else "password"
        self._message(f"Saved credentials are unavailable. Re-enter the {field} to connect.", error=True)

    @staticmethod
    def _backend_for(profile: dict) -> str:
        kind = profile.get("kind")
        return {"parquet": "parquet", "d1-live": "d1"}.get(kind, "postgres") if isinstance(kind, str) else "postgres"

    @staticmethod
    def _template_label(profile: dict) -> str:
        detail = (f"{profile['user']}@{profile['host']}:{profile['port']}/{profile['database']}"
                  if profile["kind"] == "postgres-live" else profile.get("database") or profile["path"])
        return f"{profile['display']} · {detail}"

    def _load_identity(self, backend: str, profile: dict) -> None:
        self._profile_identities[backend] = {key: profile[key] for key in ("workspace_id", "workspace_key")
                                             if profile.get(key)}
        if backend != "parquet" and profile and not self._templates:
            self.query_one("#remember-credentials", Checkbox).value = self.session.remembers_credentials(profile)

    def _fill_profile(self, profile: dict) -> None:
        backend = self._backend_for(profile)
        if backend == "parquet":
            self._load_identity(backend, profile)
            self.query_one("#parquet-path", Input).value = profile["path"]
            self.query_one("#display-name", Input).value = profile.get("display", "")
        elif backend == "d1":
            self._fill_d1_profile(profile)
        else:
            self._fill_postgres_profile(profile)

    def _copy_profile(self, profile: dict) -> dict:
        base = name = f"Copy of {profile['display']}"
        names = {p["display"].casefold() for p in self._templates.values()}
        suffix = 2
        while name.casefold() in names:
            name = f"{base} ({suffix})"
            suffix += 1
        return {**profile, "display": name}

    def _load_template(self, key: str) -> None:
        self._template_key = key
        profile = self._templates[key]
        remember = False
        self._profile_available = True
        if self._edit:
            try:
                profile, remember = self.session.connection_edit_profile(key)
            except Exception:
                # A removed or unreadable profile must not inherit the previous target's secrets.
                self._profile_available = False
        else:
            profile = self._copy_profile(profile)
        self._credentials_missing = False
        with self.prevent(Input.Changed, Select.Changed, Checkbox.Changed):
            self.query_one("#source-backend", Select).value = self._backend_for(profile)
            self.query_one("#postgres-password", Input).value = ""
            self.query_one("#d1-token", Input).value = ""
            self.query_one("#remember-credentials", Checkbox).value = remember
            self._fill_profile(profile)
        self._reconnect_fields = None
        self._observed_fields = self._fields()
        self._show_backend()
        for button in ("#add", "#test"):
            self.query_one(button, Button).disabled = not self._profile_available
        if not self._profile_available:
            self._message("Connection settings are unavailable. Reopen the form or choose another workspace.", error=True)
        elif self._credentials_missing:
            self._missing_credentials_message()
        else:
            self._message("")

    @on(Select.Changed, "#source-template")
    def _template_selected(self, event: Select.Changed) -> None:
        if (not self._connection_form_closed and isinstance(event.value, str)
                and event.value in self._templates and event.value != self._template_key):
            self._invalidate()
            self._load_template(event.value)

    def _show_backend(self, *, focus: bool = False) -> None:
        backend = self.query_one("#source-backend", Select).value
        assert isinstance(backend, str)
        if not self._templates and backend != self._shown_backend:
            remember = self.query_one("#remember-credentials", Checkbox)
            if self._shown_backend in {"postgres", "d1"}:
                self._remember_choices[self._shown_backend] = remember.value
            if backend in self._remember_choices:
                remember.value = self._remember_choices[backend]
            self._shown_backend = backend
        for name in ("parquet", "postgres", "d1"):
            self.query_one(f"#{name}-fields").display = backend == name
        self.query_one("#remember-credentials").display = backend != "parquet"
        if focus:
            field = {"parquet": "parquet-path", "postgres": "postgres-host", "d1": "d1-account"}[backend]
            if self._pagila:
                field = "postgres-password"
            self.query_one(f"#{field}", Input).focus()

    def _fields(self) -> tuple[str, ...]:
        # Keep PostgreSQL indexes (including Remember at 10) unchanged.
        fields = (str(self.query_one("#source-backend", Select).value),
                self.query_one("#display-name", Input).value.strip(),
                self.query_one("#parquet-path", Input).value.strip(),
                *(self.query_one(f"#postgres-{name}", Input).value.strip() for name in ("host", "port", "database", "user")),
                self.query_one("#postgres-password", Input).value,
                self.query_one("#postgres-schema", Input).value.strip(),
                str(self.query_one("#postgres-sslmode", Select).value),
                "remember" if self.query_one("#remember-credentials", Checkbox).value else "session")
        if fields[0] == "d1":
            return (fields[0], self.query_one("#display-name", Input).value, *fields[2:],
                    self.query_one("#d1-account", Input).value,
                    self.query_one("#d1-database", Input).value,
                    self.query_one("#d1-token", Input).value)
        return fields

    @staticmethod
    def _postgres_profile(fields: tuple[str, ...]) -> dict:
        return dict(zip(("host", "port", "database", "user", "password", "schema", "sslmode"), fields[3:10]))

    def _fill_postgres_profile(self, profile: dict) -> None:
        self._load_identity("postgres", profile)
        self._credentials_missing = bool(profile.get("credentials_missing"))
        defaults = {"host": "localhost", "port": "5432", "schema": "public"}
        for name in ("host", "port", "database", "user", "password", "schema"):
            self.query_one(f"#postgres-{name}", Input).value = str(profile.get(name, defaults.get(name, "")))
        self.query_one("#postgres-sslmode", Select).value = profile.get("sslmode", "prefer")
        self.query_one("#display-name", Input).value = profile.get("display", "")
        self._reconnect_fields = self._fields() if profile and not self._credentials_missing else None
        self._observed_fields = self._fields()

    @staticmethod
    def _d1_profile(fields: tuple[str, ...]) -> dict:
        return {"account_id": fields[11].strip(), "database": fields[12].strip(), "api_token": fields[13]}

    def _fill_d1_profile(self, profile: dict) -> None:
        self._load_identity("d1", profile)
        self._credentials_missing = bool(profile.get("credentials_missing"))
        for field, key in (("account", "account_id"), ("database", "database"), ("token", "api_token")):
            self.query_one(f"#d1-{field}", Input).value = profile.get(key, "")
        self.query_one("#display-name", Input).value = profile.get("display", "")
        self._reconnect_fields = self._fields() if profile and not self._credentials_missing else None
        self._observed_fields = self._fields()

    def _message(self, text: str, error: bool = False) -> None:
        for field in ("postgres-password", "d1-token"):
            secret = self.query_one(f"#{field}", Input).value
            if secret:
                text = text.replace(secret, "[redacted]")
        widget = self.query_one("#add-source-message", Static)
        widget.update(text)
        widget.set_class(error, "error")

    def _set_busy(self, busy: bool) -> None:
        if busy == self._busy:
            return
        focused = self.focused
        if busy:
            self._busy_focus = focused
        self._busy = busy
        for name in ("test", "add"):
            self.query_one(f"#{name}", Button).disabled = busy
        self.query_one("#add-source").display = not busy
        progress = self.query_one(ConnectionStatus)
        progress.display = busy
        if busy:
            fields = self._fields()
            target = fields[2] if fields[0] == "parquet" else fields[12] if fields[0] == "d1" else fields[5]
            for secret in (fields[7], fields[13] if fields[0] == "d1" else ""):
                if secret:
                    target = target.replace(secret, "[redacted]")
            progress.start(target or "data source")
            progress.query_one(Button).focus()
        else:
            if focused is None or focused is progress or progress in focused.ancestors:
                restore = self._busy_focus
                if restore is not None and restore.is_mounted and not restore.disabled:
                    selection = restore.selection if isinstance(restore, Input) else None
                    self.set_focus(restore)
                    if isinstance(restore, Input) and selection is not None:
                        def restore_selection() -> None:
                            if self.focused is restore and not self._busy and not self._connection_form_closed:
                                restore.selection = selection
                        # Run after Input's Focus event, which otherwise selects
                        # the entire field and makes the next key overwrite it.
                        restore.call_later(restore_selection)
                else:
                    self.query_one("#add", Button).focus()
            self._busy_focus = None

    def _invalidate(self) -> None:
        self._generation += 1
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None
        if self._built is not None:
            release_source(self._built[1])
            self._built = None
        if not self._connection_form_closed:
            self._set_busy(False)

    @on(Input.Changed)
    @on(Checkbox.Changed, "#remember-credentials")
    @on(Select.Changed, "#postgres-sslmode")
    def _fields_changed(self) -> None:
        if self._connection_form_closed:
            return
        fields = self._fields()
        if fields != self._observed_fields:
            self._observed_fields = fields
            self._invalidate()
            if self._profile_available:
                action = "Save and reconnect" if self._edit else "Add"
                self._message(f"Fields changed. Test or {action} to connect with these values.")

    @on(Select.Changed, "#source-backend")
    def _backend_selected(self) -> None:
        if not self._connection_form_closed:
            self._show_backend()
            self._fields_changed()

    @on(Select.Changed, "#postgres-profile")
    def _postgres_profile_selected(self, event: Select.Changed) -> None:
        if self._connection_form_closed:
            return
        self._invalidate()
        profile = self._postgres_profiles[event.value] if isinstance(event.value, int) else {}
        with self.prevent(Select.Changed, Input.Changed, Checkbox.Changed):
            self._fill_postgres_profile(profile)
        self._message("Saved credentials unavailable; re-enter the password." if self._credentials_missing else
                      "Saved connection loaded. Test or Add to connect." if profile else "")

    @on(Select.Changed, "#d1-profile")
    def _d1_profile_selected(self, event: Select.Changed) -> None:
        if self._connection_form_closed:
            return
        self._invalidate()
        profile = self._d1_profiles[event.value] if isinstance(event.value, int) else {}
        with self.prevent(Select.Changed, Input.Changed, Checkbox.Changed):
            self._fill_d1_profile(profile)
        self._message("Saved credentials unavailable; re-enter the token." if self._credentials_missing else
                      "Saved connection loaded. Test or Add to connect." if profile else "")

    def _connection_profile(self, fields: tuple[str, ...]) -> dict:
        backend = fields[0]
        if backend == "parquet":
            profile = {"kind": "parquet", "path": fields[2]}
        elif backend == "d1":
            profile = {"kind": "d1-live", **self._d1_profile(fields)}
            if self._credentials_missing and not profile["api_token"]:
                raise CredentialError("Re-enter the missing API token before connecting.")
        else:
            profile = {"kind": "postgres-live", **self._postgres_profile(fields)}
            if self._pagila and not profile["password"]:
                raise CredentialError("Enter your Docker database password to connect to Pagila.")
            if self._credentials_missing and not profile["password"]:
                raise CredentialError("Re-enter the missing password before connecting.")
            if not all(profile[key] for key in ("host", "port", "database", "user", "schema")):
                raise ValueError("Host, port, database, user and schema are required.")
            try:
                port = int(profile["port"])
            except ValueError:
                raise ValueError("Port must be a number between 1 and 65535.") from None
            if not 1 <= port <= 65535:
                raise ValueError("Port must be between 1 and 65535.")
        if self._clone_id:
            profile["workspace_id"] = self._clone_id
        else:
            profile.update(self._profile_identities.get(backend, {}))
        return {**profile, "display": fields[1]}

    def _begin(self, add: bool) -> None:
        if self._connection_form_closed or self._busy or not self._profile_available:
            return
        fields = self._fields()
        if fields != self._observed_fields:
            self._invalidate()
            self._observed_fields = fields
        self._set_busy(True)
        self._message("Connecting… Cancel to return without saving.")
        self._worker = self.run_worker(self._connect(fields, self._generation, add),
                                       name="Source connection", group="source-connect", exit_on_error=False)

    def _save_edit(self, source: DataSource, profile: dict, fields: tuple[str, ...]) -> bool:
        try:
            self.session.apply_connection_edit(self._template_key, source, profile, remember=fields[10] == "remember")
        except Exception as exc:
            self._built = None
            release_source(source)
            if isinstance(exc, ConnectionEditError):
                message = str(exc)  # Session exposes only sanitized edit failures through this type.
            elif isinstance(exc, CredentialError):
                message = "Could not update stored credentials. Unlock your system keyring and try again."
            else:
                message = "Could not save the connection. Check local settings permissions and try again."
            self._message(message, error=True)
            return False
        return True

    async def _connect(self, fields: tuple[str, ...], generation: int, add: bool) -> None:
        def current() -> bool:
            return (not self._connection_form_closed and generation == self._generation and fields == self._fields()
                    and (not self._templates or self.query_one("#source-template", Select).value == self._template_key))
        try:
            if not current():
                return
            try:
                profile = self._connection_profile(fields)
            except (CredentialError, ValueError) as exc:
                self._message(str(exc), error=True)  # Local field validation; never a driver error.
                return
            if self._built is not None and self._built[0] == fields:
                source = self._built[1]
            else:
                source = await build_connection(lambda: build_saved_source(self.session, profile=profile),
                                                timeout=self.CONNECTION_TIMEOUT)
                if not current():
                    release_source(source)
                    return
                if self._pagila and not all(
                    any(column.name == required for column in source.datasets.get(table, {}).get("columns", ()))
                    for table, required in _PAGILA_COLUMNS
                ):
                    release_source(source)
                    self._message("Pagila tables not found. Check that the imported database exposes "
                                  "public.film (film_id) and public.rental (rental_id) to this user.", error=True)
                    return
                self._built = (fields, source)
            if add:
                if self._edit:
                    if not self._save_edit(source, profile, fields):
                        return
                else:
                    if not source.workspace_key:
                        profile.pop("workspace_key", None)
                    if source.workspace_id:
                        profile["workspace_id"] = source.workspace_id
                    if source.kind == "postgres-live" and fields != self._reconnect_fields:
                        profile["display"] = source.display
                        self.session.remember_postgres(profile, persist=fields[10] == "remember")
                    if source.kind == "d1-live" and fields != self._reconnect_fields:
                        profile.update(source.d1)
                        profile["display"] = source.display
                        self.session.remember_d1(profile, persist=fields[10] == "remember")
                    if source.kind in {"postgres-live", "d1-live"}:
                        self.app.notify("Connected using saved credentials." if fields == self._reconnect_fields else
                                        "Credentials saved in system keyring." if fields[10] == "remember" else
                                        "Connected for this session only; credentials were not saved.", title="Connection credentials")
                self._built = None
                self._connection_form_closed = True
                self.dismiss(source)
            else:
                self._message(f"{source.display} · {source.server_version} · {len(source.datasets)} tables · "
                              + (", ".join(source.datasets) or "no user tables"))
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            if current():
                self._message(f"Connection timed out after {self.CONNECTION_TIMEOUT:g}s. Retry to connect.", error=True)
        except CredentialError:
            if current():
                self._message("Credentials unavailable. Re-enter credentials, unlock your keyring or uncheck Remember "
                              "for this session only.", error=True)
        except (EngineError, OSError, RuntimeError, ValueError) as exc:
            if current():
                self._message(str(exc) if not self._edit and fields[0] == "parquet" else self._connection_error(fields), error=True)
        except Exception:
            if current():
                self._message(self._connection_error(fields), error=True)
        finally:
            if generation == self._generation:
                self._worker = None
                if not self._connection_form_closed:
                    self._set_busy(False)

    @staticmethod
    def _connection_error(fields: tuple[str, ...]) -> str:
        if fields[0] == "parquet":
            return "Could not open Parquet. Check the local file path, format and read permissions."
        if fields[0] == "d1":
            return "Could not connect to Cloudflare D1 or save credentials. Check account ID, database name or UUID, API token and access permissions."
        return "Could not connect to PostgreSQL or save credentials. Check host, port, database, user, password, schema, TLS mode and access permissions."

    def action_cancel(self) -> None:
        self._connection_form_closed = True
        self._invalidate()
        self.query_one("#postgres-password", Input).value = ""
        self.query_one("#d1-token", Input).value = ""
        self.dismiss(None)

    def on_unmount(self) -> None:
        self._connection_form_closed = True
        self._invalidate()

    @on(Button.Pressed, ".connection-cancel")
    def _cancel_connection(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_cancel()

    def action_test(self) -> None:
        self._begin(add=False)

    def action_add(self) -> None:
        self._begin(add=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "test":
            self.action_test()
        elif event.button.id == "add":
            self.action_add()
        elif event.button.id == "cancel":
            self.action_cancel()
