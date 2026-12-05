# magazine: claude / codex を起動する前に、使えるアカウントを選んでおくだけのラッパー。
#
# 方針: CLI 本体には干渉しない。
#   起動前に「必要なら切り替える」だけを行い、あとは素の claude / codex を exec する。
#   稼働中の切り替えは常駐監視（mag watch）が Keychain を書き換えて行うので、
#   端末を横取りする必要はない。TUI を擬似端末で包むと、キーボードプロトコルの
#   ネゴシエーションや改行の扱いが壊れる。
#
# 無効化したいときは `command claude ...` か、このファイルを削除するだけ。

function _magazine_has_accounts
    set -l account_file $HOME/.config/magazine/accounts.json
    if set -q MAGAZINE_HOME
        set account_file $MAGAZINE_HOME/accounts.json
    end
    test -f "$account_file"; or test -f "$HOME/.claude-magazine/accounts.json"
end

function claude --description 'claude (magazine: pick an account first)'
    if _magazine_has_accounts; and command -q mag
        command mag _claude-launch $argv
    else
        command claude $argv
    end
end

function codex --description 'codex (magazine: pick an account first)'
    if not _magazine_has_accounts
        command codex $argv
        return $status
    end

    if contains -- "$argv[1]" login logout mcp plugin update doctor completion app sandbox debug
        command codex $argv
        return $status
    end

    command mag auto --no-probe --provider codex >/dev/null 2>&1
    command codex $argv
    return $status
end

# Antigravity CLI。magazine server に繋いでいるときは、サーバーが選んだアカウントの
# ログインを起動前に受け取る（agy には中継の入口が無いため）。
function agy --description 'agy (magazine: pick an account first)'
    if _magazine_has_accounts; and command -q mag
        command mag auto --no-probe --provider antigravity </dev/null
    end
    command agy $argv
    return $status
end
