#!/bin/zsh
cd -- "${0:A:h}" || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if [[ -x .venv/bin/python ]] && command -v gh >/dev/null; then
  .venv/bin/python giftsniper.py
else
  echo "Нужны окружение бота и GitHub CLI. Можно добавить GIFTSNIPER_FREE_KEY в GitHub Actions вручную."
fi
read '?Нажми Enter, чтобы закрыть окно.'
