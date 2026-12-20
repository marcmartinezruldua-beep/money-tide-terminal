#!/bin/bash
cd "$(dirname "$0")"
printf '\e[8;52;150t'                     # make the Terminal window big enough
export TIDE_HOME="$(pwd)/data"            # keep state, logs and alerts next to the app
python3 -m pip install -q -r requirements.txt 2>/dev/null || python3 -m pip install -q --user -r requirements.txt
python3 tide_terminal.py "$@"
