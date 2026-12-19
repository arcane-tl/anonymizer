# Homebrew (formula + cask) — macOS

**Product name (Finder):** Anonymizer.app  
**CLI command:** `anonymize`  

For **Windows** (Setup.exe, Apps & features uninstall), see [../windows/README.md](../windows/README.md).

| Package | Token | What you get |
|---------|--------|----------------|
| Formula | `anonymizer` | CLI on PATH |
| Cask | `anonymizer-app` | **Anonymizer.app** in `/Applications` |

Different tokens on purpose: if formula and cask share a name, Homebrew **skips linking** the CLI (`cask is installed, skipping link`).

## Full Mac install (one command)

```bash
brew tap arcane-tl/anonymizer
brew trust arcane-tl/anonymizer    # Homebrew 6+ required once
brew install --cask anonymizer-app # pulls formula + installs app

anonymize doctor
open -a Anonymizer
```

**Important:** not in official `homebrew/core` / `homebrew/cask` — tap + trust first.

Tap: [arcane-tl/homebrew-anonymizer](https://github.com/arcane-tl/homebrew-anonymizer)

### Troubleshooting

| Error / symptom | Fix |
|-----------------|-----|
| `No Cask with this name exists` | `brew tap arcane-tl/anonymizer` |
| Untrusted tap | `brew trust arcane-tl/anonymizer` |
| `command not found: anonymize` after cask install | Old cask token conflict: see migration below |
| `anonymizer cask is installed, skipping link` | `brew uninstall --cask anonymizer` then `brew link --overwrite anonymizer` |
| App “damaged” | Published releases are notarized: prefer `brew reinstall --cask anonymizer-app`. `xattr -cr /Applications/Anonymizer.app` only for old or ad-hoc unsigned builds |
| `--review-window` / app Review: needs tkinter | Formula depends on `python-tk@3.12` (1.3.1+). `brew reinstall anonymizer` |
| Old “Failed changing dylib ID” (lingua) | Fixed in 1.3.1+ via `preserve_rpath`. `brew update && brew upgrade anonymizer` |
| `depends_on macos: :catalina` is disabled | Homebrew 6 removed that symbol. Fixed in tap (cask no longer declares it). `brew update && brew upgrade anonymizer anonymizer-app` |

## CLI only

```bash
brew install anonymizer
anonymize --version
```

Default spaCy models: **en_core_web_lg** + **fi_core_news_lg** (best NER quality; larger first install).  
Optional Swedish and smaller models: see [docs/models.md](../../docs/models.md).

## Upgrade / reinstall / uninstall

```bash
brew update
brew upgrade anonymizer anonymizer-app

brew reinstall anonymizer anonymizer-app
brew link --overwrite anonymizer && hash -r

brew uninstall --cask anonymizer-app
brew uninstall anonymizer
```

## Migration from cask token `anonymizer` → `anonymizer-app`

The old cask token is **gone from the tap**. Uninstall may need `--force` or a manual Caskroom cleanup:

```bash
# 1) Remove old cask (try force if plain uninstall errors)
brew uninstall --cask --force anonymizer

# If you still see errors about Caskroom/.../Anonymizer.app:
rm -rf "$(brew --prefix)/Caskroom/anonymizer"
rm -rf /Applications/Anonymizer.app

# 2) Install new cask + ensure CLI is linked
brew install --cask anonymizer-app
brew reinstall anonymizer          # optional if already installed
brew link --overwrite anonymizer
hash -r

anonymize --version
open -a Anonymizer
```

## Developer: sync monorepo → tap

Preferred:

```bash
./packaging/homebrew/sync-tap.sh
# after a release, optionally:
./packaging/homebrew/sync-tap.sh --commit "anonymizer 1.5.2"
git -C "$(brew --repository arcane-tl/anonymizer)" push origin HEAD
```

Manual equivalent:

```bash
TAP="$(brew --repository arcane-tl/anonymizer)"
mkdir -p "$TAP/Formula" "$TAP/Casks"
cp packaging/homebrew/anonymizer.rb "$TAP/Formula/anonymizer.rb"
cp packaging/homebrew/Casks/anonymizer-app.rb "$TAP/Casks/anonymizer-app.rb"
# Homebrew loads Formula/ and Casks/ only — never leave a root anonymizer.rb
rm -f "$TAP/anonymizer.rb" "$TAP/Casks/anonymizer.rb"
```

Release helper:

```bash
./packaging/homebrew/update-for-release.sh \
  --version X.Y.Z \
  --source-sha <tarball> \
  --cask-sha <Anonymizer-X.Y.Z.zip>
```

## Local GUI without cask

```bash
./packaging/macos/install-app.sh --dest /Applications
```
