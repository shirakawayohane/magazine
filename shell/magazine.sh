# magazine: claude / codex を起動する前に、使えるアカウントを選んでおくだけのラッパー。
# bash / zsh 用。fish は shell/magazine.fish を使う。
#
# 方針: CLI 本体には干渉しない。起動前に「必要なら切り替える」だけを行い、
# あとは素の claude / codex を exec する。稼働中の切り替えは常駐監視が行う。
#
# 外すときは、読み込んでいる行を .bashrc / .zshrc から消すだけ。

_magazine_py() {
  command mag "$@"
}

claude() {
  local accounts="${MAGAZINE_HOME:-$HOME/.config/magazine}/accounts.json"
  if { [ -f "$accounts" ] || [ -f "$HOME/.claude-magazine/accounts.json" ]; } && command -v mag >/dev/null 2>&1; then
    _magazine_py _claude-launch "$@"
  else
    command claude "$@"; return $?
  fi
}

codex() {
  local accounts="${MAGAZINE_HOME:-$HOME/.config/magazine}/accounts.json"
  [ -f "$accounts" ] || [ -f "$HOME/.claude-magazine/accounts.json" ] || {
    command codex "$@"; return $?
  }
  case "${1:-}" in
    login|logout|mcp|plugin|update|doctor|completion|app|sandbox|debug)
      command codex "$@"; return $? ;;
  esac
  _magazine_py auto --no-probe --provider codex >/dev/null 2>&1
  command codex "$@"
}

# Antigravity CLI。magazine server に繋いでいるときは、サーバーが選んだアカウントの
# ログインを起動前に受け取る（agy には中継の入口が無いため）。
agy() {
  local accounts="${MAGAZINE_HOME:-$HOME/.config/magazine}/accounts.json"
  if [ -f "$accounts" ] && command -v mag >/dev/null 2>&1; then
    _magazine_py auto --no-probe --provider antigravity </dev/null
  fi
  command agy "$@"
}
