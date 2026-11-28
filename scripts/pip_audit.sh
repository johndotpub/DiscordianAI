#!/usr/bin/env bash
# Audit installed dependencies with two documented PyNaCl exceptions.
#
# discord.py[voice] caps PyNaCl below 1.6, so the fixed 1.6.2 cannot be
# installed. PYSEC-2026-1448 and PYSEC-2026-3002 cover libsodium's
# crypto_core_ed25519_is_valid_point, which discord.py's voice client never
# calls; it uses nacl.secret.SecretBox, nacl.secret.Aead and nacl.utils only.
# Remove both ignores once discord.py allows PyNaCl 1.6 or newer.

set -euo pipefail

exec pip-audit \
    --ignore-vuln PYSEC-2026-1448 \
    --ignore-vuln PYSEC-2026-3002 \
    "$@"
