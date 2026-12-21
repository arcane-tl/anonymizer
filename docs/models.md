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

## Finnish names and Voikko

Voikko is optional morphology, not a name list. The Mac and Windows installers set it up. On Linux, install `libvoikko` and the Finnish dictionary (`voikko-fi`). There is no config key. If the library or the dictionary is missing, the common-word checks and the name linking below are skipped and the rest of the run continues.

On a Finnish pass, a confirmed multi-token person is one cluster for that document only. Other capitalized tokens in the same document that lemmatize to the given name or the surname share its `[PERSON_n]`. Voikko can offer more than one baseform for a single token; the token matches when any of those baseforms hits exactly one person. A surname that the dictionary only knows as a noun or a place still matches inside a cluster that was opened by a real name. A token that fits two people is left unlinked. Tokens shorter than three letters, lowercase tokens, and contract-role words are not linked.

A single token is kept when one of its analyses is a given name (`etunimi`), even if the part-of-speech tag looks like an ordinary noun. A capitalized ordinary word at the start of a sentence stays a review proposal. That includes a surname which is also a common word and which Voikko does not call a given name. An inflected given name at the start of a sentence is still redacted, because the analysis is still `etunimi`.

English and Swedish documents do not ask Voikko for lemmas. They use the spaCy lemma and a possessive strip (`Jane's` with `Jane Smith` in the same document).

With review off, the placeholder replaces each inflected form and each company short form, and does not leave the case ending behind. Saving a review does the same for a finding you leave on: every linked inflection, alias, newline-wrapped name, and ALL-CAPS form is redacted with that placeholder. Turning the finding off leaves those original wordings in clear text.

## Optional local LLM (Ollama)

The LLM layer is off unless you pass `--llm`. The local provider is Ollama. The default tag is **`gemma4:e4b`**. On a machine with 16 GB of RAM or more, **`gemma4:12b`** is the higher-quality tag. The remote xAI provider is unchanged and still defaults to `grok-4.5`.

The model sees the whole document. Each call gets at most 12,000 characters (`llm_chunk_chars`), cut on a paragraph, line, or sentence, with 400 characters of overlap (`llm_chunk_overlap`) so a name on the cut is whole in the next chunk. Ollama is asked for a JSON array of `{type, text}` objects and told not to spend the call on a thinking trace (`think: false`). An older server that rejects the schema or the `think` field is retried without the field it refused.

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

GLiNER is off unless you pass `--gliner`. `use_gliner: true` in a config file is not enough, so an untrusted config cannot start a model download. It runs `urchade/gliner_multi_pii-v1` (Apache-2.0), pinned to a recorded commit, through Presidio's ONNX loader and only emits person, organization, and address spans for English and Finnish. Finnish IDs, phones, and plates stay on the rule recognizers. Stored scores are capped at 0.74 so a GLiNER span cannot outrank spaCy or a pattern. When the raw score is at least 0.55, a same-type overlap is recorded on the spaCy hit before merge. A GLiNER-only span is a review proposal unless a pattern, denylist, or company-stem hit agrees (`gliner_auto_redact: corroborate`). `always` auto-redacts those spans. `never` leaves them as proposals. An alias that exists only because of that GLiNER hit does not count as agreement.

```bash
pip install 'anonymizer[gliner]'
anonymize doc.pdf --gliner
```

The first online run exports `model.onnx` into `~/.cache/anonymizer/gliner/`. That export needs the `onnx` package, which the `gliner` extra installs. `--offline` does not download or export. If `gliner`, `onnxruntime`, or the ONNX files are missing, the layer logs a warning and the rest of the pipeline continues. `gliner_model` may be the known hub id, `org/name` plus `@` and a 40-character commit, or a local directory that already contains `model.onnx` and `gliner_config.json`. A path that contains `..` is rejected. `gliner_threshold` defaults to 0.5.

## Optional FinBERT Finnish NER

The default Finnish model stays **spaCy `fi_core_news_lg`**. `Kansallisarkisto/finbert-ner` (MIT) is an opt-in backend and a benchmark, not a replacement.

```yaml
fi_ner_backend: spacy    # spacy (default) | finbert
finbert_model: Kansallisarkisto/finbert-ner
```

```bash
pip install 'anonymizer[finbert]'
anonymize sopimus.pdf --fi-ner finbert
anonymize ner-bench samples/fi samples/en
anonymize ner-bench --json /tmp/ner-bench.json
```

`--fi-ner finbert` changes only the Finnish pass. A config value of `fi_ner_backend: finbert` does not. English and Swedish stay on spaCy. The known model id is pinned to a recorded commit; any other remote id needs `@` and a 40-character commit. Weights load with remote code disabled and safetensors required. The pipeline keeps PERSON, ORG, and LOC/GPE (as LOCATION), at score 0.75, source `finbert:fi`. Y-tunnus, HETU, and the other structural IDs stay on the rule recognizers. JON, FIBC, DATE, PRODUCT, and EVENT are reported by the benchmark and are not added to the redaction list.

FinBERT does **not** run the spaCy POS filters. A single-token common Finnish word is still dropped when Voikko is installed. Other single-token names stay in the result list and follow the same proposal rules as spaCy (multi-token PERSON names are kept, uncorroborated ORG and LOCATION stay proposals). If transformers or the weights are missing, the run logs a warning and uses spaCy Finnish instead.

`anonymize ner-bench` prints spaCy Finnish and FinBERT side by side. With no paths it reads `samples/fi` and `samples/en` from the current directory. If FinBERT is not installed it prints `finbert: unavailable: …`, still prints the spaCy section, and exits 0.

### Comparison corpus

These nine files are the 1.5.2 and 1.5.3 comparison set. Do not treat them as extra recognizer rules. In 1.5.3 a `--no-review` run reports 183 unique placeholders and 567 mentions. 1.5.2 reported 570. The three fewer mentions are in `nd_contract_manual.pdf`, where a name no longer matches inside a longer word, so `State Auditor` stays readable.

| Path | Role |
|------|------|
| `samples/fi/sopimus_esimerkki.md`, `hankintasopimus_testi.docx`, `hankintamuistio.pdf`, `samples/fi/palvelusopimus_suomenkieliset_nimet_testi.docx` | Finnish samples (4) |
| `samples/en/supplier_memo.md`, `service_agreement_sample.docx`, `loc_purchase_agreement.pdf`, `maine_publishing_agreement.pdf`, `nd_contract_manual.pdf` | English samples (5) |
| `samples/README.md` | Sources and the manual commands. `samples/out/` is gitignored |
| `tests/fixtures/contract_en.txt`, `contract_fi.txt` | Synthetic contracts |
| `tests/contract_expected_pii.py` | Strings that must disappear (`test_contract_templates.py`) |
| `tests/fixtures/realworld/` | Precision corpus (`SOURCES.md`, `test_realworld_precision.py`) |
| `tests/fixtures/sample_en.docx`, `sample_en.pdf` | Extract fixtures |
| `examples/plugins/employee_id.yaml` | Plugin sample, not a detection corpus |
