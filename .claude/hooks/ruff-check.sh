#!/bin/bash
# PostToolUse hook. Runs `ruff check` on the Python file that was just edited
# and hands any problems back to Claude. It never changes the file.

file=$(grep -oE '"file_path": *"([^"\\]|\\.)*"' | head -n 1 | sed -E 's/^"file_path": *"(.*)"$/\1/')
file=${file//\\\\//}
[[ $file == *.py && -f $file ]] || exit 0

if command -v ruff >/dev/null 2>&1; then
    ruff=(ruff)
elif python -m ruff --version >/dev/null 2>&1; then
    ruff=(python -m ruff)
elif py -m ruff --version >/dev/null 2>&1; then
    ruff=(py -m ruff)
else
    echo '{"systemMessage": "ruff is not installed, so the style check was skipped. Install it with: pip install ruff"}'
    exit 0
fi

if ! problems=$("${ruff[@]}" check --output-format concise "$file" 2>&1); then
    echo "$problems" >&2
    exit 2
fi
