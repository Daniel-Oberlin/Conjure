#!/usr/bin/env bash
# Superseded by scripts/bootstrap.sh (uv + uv.lock, then `python -m conjure.install`); kept so old notes
# that say "./scripts/setup.sh" still work. The old behaviour also installed system packages and the voice
# extras: --system and the default extras keep that.
exec "$(dirname "$0")/bootstrap.sh" --system "$@"
