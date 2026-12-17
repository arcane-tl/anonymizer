# spaCy models: defaults, switching size, and extra languages

Anonymizer uses **spaCy** for neural NER (people, organisations, places).  
**Structural detectors** (Finnish hetu / Y-tunnus / plates / VAT, emails, phones, IBAN, VIN, URLs, street patterns) do **not** depend on model size.

## Default install (quality-first)

Installers ensure **English + Finnish large** models via:

```bash
python -m anonymizer.install_models --langs en,fi --size lg --fallback
```

**Precheck:** if models already load, installers **skip download** and print that they are ready (safe to re-run; no reinstall needed). If `anonymize doctor` is green for EN+FI, you can ignore older brew “model install” warnings.

| Language | Default package |
|----------|-----------------|
| English | `en_core_web_lg` |
| Finnish | `fi_core_news_lg` |

| Channel | How to choose size |
|---------|-------------------|
| macOS/Linux `install.sh` | `--models lg` (default), `md`, or `sm` |
| Windows `install.ps1` | `-Models lg` (default), `md`, or `sm` |
| Homebrew | post-install runs `install_models` for **lg** EN+FI |
| Windows Setup build | `-Models lg` (default); use `sm` for a smaller artifact |

First install with **lg** can take several minutes and roughly **600–700 MB** of model data for EN+FI combined. That is intentional: better PERSON/ORG detection out of the box.

Runtime resolution (when several sizes are installed): **lg → md → sm** for each language (see `SPACY_MODELS` / `SPACY_FALLBACKS` in `config.py`).

## Switch model size or reinstall models

Use the **same Python** that runs `anonymize` (venv, Homebrew libexec, or Windows `runtime\python.exe`).

```bash
# Preferred size (lg = best quality, sm = smaller/faster)
python -m anonymizer.install_models --langs en,fi --size lg --fallback
python -m anonymizer.install_models --langs en,fi --size sm
python -m anonymizer.install_models --check
```

**Homebrew** (formula’s own Python — do not use bare system `pip install en_core_web_lg`):

```bash
brew postinstall anonymizer
# or:
"$(brew --prefix anonymizer)/libexec/bin/python" -m anonymizer.install_models \
  --langs en,fi --size lg --fallback
```

**Windows** (user install from `install.ps1`):

```powershell
& "$env:LOCALAPPDATA\Anonymizer\.venv\Scripts\python.exe" -m anonymizer.install_models --langs en,fi --size lg --fallback
```

**Windows Setup / portable** (embedded runtime):

```powershell
& ".\runtime\python.exe" -m anonymizer.install_models --langs en,fi --size lg --fallback
```

You do **not** need to reinstall the app. Installing a smaller model does not remove a larger one; the app prefers the largest available unless you override config (below).

## Add languages (optional)

Swedish is supported in the pipeline (`--lang sv`) but **not** installed by default.

```bash
python -m anonymizer.install_models --langs sv --size lg
anonymize document.pdf --lang sv
anonymize document.pdf --lang en,sv        # mixed
```

Verify:

```bash
anonymize doctor
```

Doctor treats **en** and **fi** as required and **sv** as optional.

Norwegian/Danish can follow the same pattern later (install spaCy model + use `--lang` once wired).

## Force a specific package (config)

```yaml
# config.yaml
spacy_models:
  en: en_core_web_md
  fi: fi_core_news_md
  # sv: sv_core_news_lg

# Soft spaCy PERSON/ORG/LOCATION/CITY (default: corroborated)
# spacy_auto_redact: corroborated   # or always | never
# spacy_map_product_to_org: false   # Finnish PRODUCT→ORG; off by default
```

```bash
anonymize doc.pdf --config config.yaml
anonymize doc.pdf --spacy-auto-redact always
anonymize doc.pdf --spacy-product-org
```

Review keep-clear decisions are logged to `~/.local/state/anonymizer/fp-rejects.jsonl`
(override with `ANONYMIZER_FP_LOG`; disable with `ANONYMIZER_FP_LOG=off`). Summarize with
`anonymize fp-stats`.

## What size means for quality

| Size | Vectors | Typical use |
|------|---------|-------------|
| **sm** | none | Small install, faster load, slightly weaker NER |
| **md** | reduced | Good balance |
| **lg** | full | **Best PERSON/ORG quality** (recommended default) |

IDs and form patterns work the same on all sizes. For more detail on custom entity patterns, see [plugins.md](plugins.md).

## Re-run installers with a different size

```bash
# macOS/Linux clone
./scripts/install.sh --yes --from-source --models sm

# Windows clone
.\scripts\install.ps1 -Yes -FromSource -Models sm
```

Or only re-download models with `python -m anonymizer.install_models …` as above (preferred).

## Optional local LLM (Ollama)

The LLM layer is off unless you pass `--llm`. The local provider is Ollama. The default tag is **`gemma4:e4b`**. On a machine with 16 GB of RAM or more, **`gemma4:12b`** is the higher-quality tag. The remote xAI provider is unchanged and still defaults to `grok-4.5`.

```bash
ollama pull gemma4:e4b
ollama pull gemma4:12b    # 16 GB RAM or more
anonymize doc.pdf --llm --llm-provider ollama
anonymize doc.pdf --llm --llm-provider ollama --llm-model gemma4:12b
```

```yaml
llm_provider: ollama
llm_model: gemma4:12b
```

`--llm` is still required on the command line when the config sets `use_llm: true`. The model weights are downloaded by Ollama. They are not part of the app install.

## Optional ONNX GLiNER

GLiNER is off unless the config sets `use_gliner: true` or you pass `--gliner`. It runs `urchade/gliner_multi_pii-v1` (Apache-2.0) through Presidio's ONNX loader and only emits person, organization, and address spans for English and Finnish. Finnish IDs, phones, and plates stay on the rule recognizers. Stored scores are capped at 0.74 so a GLiNER span cannot outrank spaCy or a pattern. When the raw score is at least 0.55, a same-type overlap is recorded on the spaCy hit before merge. A GLiNER-only span is a review proposal unless a pattern, denylist, or company-stem hit agrees (`gliner_auto_redact: corroborate`). `always` auto-redacts those spans. `never` leaves them as proposals.

```bash
pip install 'anonymizer[gliner]'
anonymize doc.pdf --gliner
```

The first online run exports `model.onnx` into `~/.cache/anonymizer/gliner/`. `--offline` does not download or export. If `gliner`, `onnxruntime`, or the ONNX files are missing, the layer logs a warning and the rest of the pipeline continues. `gliner_model` may be the hub id or a local directory that already contains `model.onnx` and `gliner_config.json`. `gliner_threshold` defaults to 0.5.
