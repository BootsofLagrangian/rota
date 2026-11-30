# Provider extension contract

Providers implement the `rota.providers.Provider` protocol (defined in `src/rota/domain/contract.py`) and return
the normalised models from `rota.models` (defined in `src/rota/domain/models.py`). The entry point must resolve to a zero-argument factory:

```toml
[project.entry-points."rota.providers"]
my_provider = "my_package:Provider"
```

Fields: a unique `id` (letters, digits and hyphens, usable as a Textual ID) and `title`.
Methods: `collect() -> ProviderState`, `switch(slot: str) -> SwitchResult`.
Re-registering an existing id refuses to start. Installed plugin code runs with local privileges.

**Account.** `identity` is a stable combination of provider account id, organisation and auth kind, independent of
the slot number; it must change whenever the slot's owner changes. `observed_at` is the time of the real
measurement, never the time a cache was read. `status="ok"` only for successfully fetched data: on failure keep
showing the last bar if you like, but keep the status failed. Set `api_key`, `disabled`, `switchable` and
`limited_until` from the real account state. Never pass raw responses or exception text that may contain secrets.

**Window.** Stable key, display label, used percentage (`None` when unknown), reset time as a UTC epoch, pool.
Percentages are 0–100 and may exceed 100 for over-use; negative, NaN and infinite values normalise to `None`.
Every constraint the provider enforces must be a window; a missing one must not be filled with 0.
**Benefits** are verified facts shown separately and never influence rotation.

The built-in providers declare their minimum required windows in `src/rota/domain/rotation.py`. A new provider should add its
required quota set to `decide()`'s baseline and test that a missing window is refused. Plugins without a baseline
are only required to have the windows observed on the active account, so the adapter must return every constraint.

`collect` and `switch` are blocking; the UI runs them on a background thread and the Monitor serialises calls on one
instance. `switch` reports whether the switch really happened and what the user must do for running sessions.
Plugins that handle credentials themselves own their locking and atomic writes.

Optional account-management methods:

- `register_current() -> str`: capture the CLI login in this shell's existing provider profile. It must not
  launch a login flow, change the active credential or mutate the process-wide environment.
- `remove(slot: str, expected_key: str) -> str`: called after a confirmation dialog. Recheck the selected
  account key under the store lock before deleting its saved entry. Preserve the live CLI login and conversation
  history, coordinate with refresh consumers and report incomplete cleanup explicitly.

`Account.diagnostic` contains safe explanatory text, never raw endpoint errors. Optional `access_expires_at`,
`login_expires_at` and `retry_at` are epoch seconds for recorded expiry/retry data. Unknown values stay `None`.
