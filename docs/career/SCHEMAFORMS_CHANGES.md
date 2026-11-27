# pydantic-schemaforms: changes needed for MRIE

Found during the career module E0 spike against **26.4.6**. Item 1 is required before
MRIE can enforce its CSP on SchemaForms pages. Items 2 and 3 are nice to have.

## 1. CSP nonce for emitted `<script>` tags (required)

### Problem

MRIE sends `script-src 'self' 'nonce-…'` (no `'unsafe-inline'`). Every rendered form
contains inline `<script>` blocks with no `nonce`, so under an enforced CSP the browser
blocks them. A nested form with repeating sub-forms emitted 2 blocks (~30 KB of JS). A
conditional form emitted 1. Those scripts drive show_when, repeat add/remove, the wizard,
progress, confirm and the formatted inputs.

The library emits scripts from about 30 places. Some are bare `<script>`. Others carry
attributes, such as `<script data-schemaforms-confirm>` (`confirm.py`),
`<script data-schemaforms-show-when>` (`show_when.py`), `progress.py` and `autosave.py`.
`assets/runtime.py` also emits `<script src=…>` for the vendored HTMX, IMask and
DataTables. The list of emission sites (excluding `assets/vendor/`):

```
grep -rn '<script' --include=*.py pydantic_schemaforms | grep -v /vendor/
```

The output was clean apart from the missing nonce: no `on*=` handler attributes, no
`eval`/`new Function`, no external URLs. A nonce is the only thing needed.

### Proposed API

A new keyword, `script_nonce: str | None = None`, on:

- `render_form_html()` / `render_form_html_async()` / `FormModel.render_form()`
- `FormModel.validate()` and `validate_step()`. These store it with the other render
  options, so `render_with_errors[_async]()` and `WizardStepResult.render[_async]()` reuse it.
  Callers already pass the same options to both.
- `FormModel.render_display()`, if it emits any script
- the datatable renderer and anything else that returns markup containing `<script`

When set, **every** `<script` tag in the output gets `nonce="<value>"`. That includes
`<script src=…>` asset tags; a nonce on an external script is valid and lets apps skip
allowlisting the URL. When `None`, the output is byte-for-byte unchanged.

### Implementation suggestion

Apply it once at the final output point rather than at 30 emission sites. For example,
`render_form.py` already wraps the result (`wrap_with_schemaforms_markers`) at the end of
`render_form_html`. A single helper could do it:

```python
_NONCE_RE = re.compile(r"^[A-Za-z0-9+/_=-]{8,128}$")
_SCRIPT_OPEN_RE = re.compile(r"<script\b(?![^>]*\snonce=)", re.IGNORECASE)


def apply_script_nonce(markup: str, nonce: str | None) -> str:
    if nonce is None:
        return markup
    if not _NONCE_RE.fullmatch(nonce):
        raise ValueError("script_nonce must be a base64/base64url token")
    return SafeHTML(_SCRIPT_OPEN_RE.sub(f'<script nonce="{nonce}"', markup))
```

- **Validate the nonce** (base64/base64url charset only) and raise on anything else. It's
  written into an attribute, so a value containing `"` would be an injection.
- Don't double-add a nonce: skip tags that already have one.
- `layout_engine.py` uses `_SCRIPT_RE` to strip scripts from nested layout assets
  (around line 456). Make sure the nonce pass runs after that, on the final string.
- Check every path that returns markup without going through `render_form_html`:
  `render_with_errors`, the wizard step result, `render_display`, the datatable renderer,
  and live validation (`live_validation.py`, `validation.py:751`).

### Optional: `style_nonce`

The library also emits `<style>` blocks (2–3 per form). MRIE allows `'unsafe-inline'`
for styles, so it doesn't need this. Apps with a strict `style-src` would. Same mechanism.

### Tests

- For each framework (`bootstrap`, `material`, `none`) and layout (vertical, tabs,
  accordion, wizard with and without `save_steps`, `model_list`, datatable), and a model
  using every `ui_element` that emits JS: render with `script_nonce="abc123DEF456"`.
  Assert the count of `<script` equals the count of `nonce="abc123DEF456"`.
- `render_with_errors()` after a failed `validate(..., script_nonce=…)` keeps the nonce.
- The wizard `validate_step()` → `render()` keeps the nonce.
- `script_nonce=None` output equals the current output (snapshot).
- `script_nonce='x" onload="alert(1)'` raises `ValueError`.

### Docs

Add a "Content-Security-Policy" subsection to the Security reference (and to
`assets/ai/*_app_instructions.md`). It should cover: pass the per-request nonce as
`script_nonce` to both render and validate; `include_framework_assets` inlined CSS needs
`style-src 'unsafe-inline'` or `style_nonce`; and an HTMX note (below).

### HTMX note for the docs

For a form swapped in by HTMX, the fragment response carries a *new* nonce that doesn't
match the page's CSP. HTMX re-creates the swapped `<script>` elements and only executes
them if `htmx.config.inlineScriptNonce` is set to the page's nonce. Apps should set that
config on the page (MRIE will). Nonces on the fragment's scripts are then harmless.

## 2. Server-side `show_when` (nice to have)

`show_when` only hides fields in the browser. A field that's required only when visible
has to be enforced with a `@model_validator`. In the spike, `mode="url"` with an empty
`url` validated successfully. Either document this prominently in the Validation
reference, or add something like `Field(required_when={"field": "mode", "equals": "url"})`
that the server enforces with the same condition `show_when` uses.

## 3. HTML comment markers default (nice to have)

`include_html_markers` defaults to `True` and emits `<!--- Start/End Pydantic-SchemaForms -->`
comments into every response. Those comments ship to every visitor, and MRIE's rules
forbid HTML comments in output. Consider defaulting it to `False`, or to `debug`.
MRIE passes `False` explicitly either way.

## How MRIE uses this

Until a release with item 1 ships, MRIE's form adapter (`src/functions/career/forms.py`)
adds the nonce itself with the same regex on the library's output. When the library
release lands, MRIE bumps the pin, passes `script_nonce=csp_nonce` and deletes the
rewrite. A test asserts every `<script` on career pages carries the request nonce, so
the swap is verified.
