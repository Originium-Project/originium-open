#!/usr/bin/env bash
# nudge.sh SESSION MESSAGE-FILE: type one line into a local lead's tmux pane, but only when the pane is at its input
# prompt. Typing and pressing Enter into a pane that shows a permission or choice dialog would answer the dialog, so if
# a dialog is showing, nothing is typed and the script says so (exit 3).
# Nothing from the message reaches a shell: the session name must be letters, digits, "-" or "_".
# Exits: 0 sent, 2 no pane or bad input, 3 dialog showing, 6 pane not verifiably ready (capture failed, empty, busy, no
# supported empty composer) or another nudge holds the lock: nothing typed. After the paste: 7 delivery unconfirmed
# (check the pane before nudging again), 8 the draft is still visible in the composer.
# Requires a successful capture, no dialog or busy marker in the last 12 non-blank lines, and a cursor on a recognized
# empty composer. Codex and Gemini frames are matched with their footers; Claude Code boxes by claude_box (also in the
# C locale).
# Two nudges at once could both see the ready prompt and type (lines run together, or the second lands after the model
# started). So the check, the typed line, Enter and verification run under one flock per session on
# $NUDGE_LOCK_DIR/nudge-SESSION.lock (default ${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID); a second nudge waits up to
# NUDGE_LOCK_WAIT_S (30 s, exit 6 after that) and then checks the pane afresh. A caller that already holds the lock
# sets NUDGE_LOCK_HELD=<session> to skip acquisition.
# The message file must be a readable regular file; it is read once with every step checked, and an empty message
# (newlines dropped) is refused before tmux is used.
set -u
S=$1; F=$2
[[ "$S" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "NOT SENT to $S: bad session name"; exit 2; }
[ -f "$F" ] && [ -r "$F" ] || { echo "NOT SENT to $S: the message file is not a readable regular file: $F"; exit 2; }
MSG=$(tr -d '\n' < "$F") || { echo "NOT SENT to $S: the message file could not be read: $F"; exit 2; }
[ -n "$MSG" ] || { echo "NOT SENT to $S: the message is empty: $F"; exit 2; }
if [ "${NUDGE_TIMED:-}" = 1 ] && [ "${#MSG}" -gt 300 ]; then
  echo "URGENT NUDGE REFUSED: $S message exceeds 300 characters" >&2; exit 2
fi
DIALOG_RE='Enter to confirm|Esc to cancel|Do you want to (proceed|make|create|allow|run)|trust this folder|❯ *[0-9]+\.|\(y/n\)|Yes, I trust|No, exit'
BUSY_RE='esc to interrupt|Working\.\.\.|Thinking\.\.\.|(─){2}[[:space:]].*Working[[:space:]](─){2}|⠋|⠙|⠹|⠸|⠼|⠴|⠦|⠧|⠇|⠏'

is_pi_rule() { local x=$1; x=${x//[[:space:]]/}; [[ "$x" == *──────────* ]] && [ -z "${x//─/}" ]; }

# 0: our draft is visible, 1: recognized empty composer, 2: unknown.
draft_state() {
  local body=$1 alt=${2-}
  local collapsed='^\[Pasted Content ([0-9]+) chars\]$'
  body=${body%"${body##*[![:space:]]}"}
  alt=${alt%"${alt##*[![:space:]]}"}
  [ -n "$body" ] || return 1
  [[ "$body" == "$msg" ]] && return 0
  [ -n "$alt" ] && [[ "$alt" == "$msg" ]] && return 0
  if [[ "$layout" == codex || "$layout" == 'prompt:›' ]]; then
    [[ "$body" =~ $collapsed && "${BASH_REMATCH[1]}" == "${#msg}" ]] && return 0
  fi
  return 2
}

# Claude Code box, called by box_state (uses its L, styled_lines, n): rule (maybe titled), "❯" + no-break space and the
# text (continued on rows indented by two), plain rule, model line, mode line, then only blank or agent rows.
# 3: no Claude box at the cursor; otherwise as box_state. Bytes, not characters, so it also works in the C locale.
claude_box() {
  local nb=$'\xc2\xa0' esc=$'\033' r=$cy k body rows flat
  local sgr="${esc}\\[[0-9;]*m"
  while ((r >= 0)) && [[ "${L[r]}" != "❯$nb"* ]]; do
    { is_pi_rule "${L[r]}" || ((cy - r > 40)); } && return 3
    r=$((r - 1))
  done
  ((r >= 1)) || return 3
  layout=claude
  is_pi_rule "${L[r-1]}" || [[ "${L[r-1]}" =~ ^(─)+\ .+\ ─[[:space:]]*$ ]] || return 2
  for ((k = r + 1; k < n; k++)); do is_pi_rule "${L[k]}" && break; done
  ((k > cy && k + 2 < n)) || return 2
  [[ "${L[k+1]}" =~ ^\ \ [[:alpha:]]+\ [0-9]+(\.[0-9]+)*(\ ·\ .*)?$ ]] || return 2
  [[ "${L[k+2]}" =~ ^\ \ (⏵⏵\ |paste\ again\ to\ expand) ]] || return 2
  for ((rows = k, k = k + 3; k < n; k++)); do
    [[ -z "${L[k]//[[:space:]]/}" || "${L[k]}" =~ ^\ \ (●|◯)\  ]] || return 2
  done
  body=${L[r]#"❯$nb"}; body=${body%"${body##*[![:space:]]}"}
  if ((rows == r + 1)); then
    if [ -z "$body" ] || [[ "${styled_lines[r]}" =~ ^(${sgr})*❯${nb}(${sgr})*${esc}\[2m[^${esc}]*(${sgr}|[[:space:]])*$ ]]; then
      [ "$cx" = 2 ] && return 1
      return 2
    fi
    [[ "$body" =~ ^\[Pasted\ text\ \#[0-9]+\]$ ]] && { ((${#msg} > 800)) && return 0; return 2; }
  fi
  # tmux drops trailing blanks and wrapped rows break at spaces and inside words, so compare without spaces.
  flat=$body
  for ((k = r + 1; k < rows; k++)); do flat+=${L[k]}; done
  flat=${flat//[[:space:]]/}
  [[ -n "$flat" && "$flat" == "${msg//[[:space:]]/}" ]] && return 0
  return 2
}

box_state() {
  local L styled_lines n bot top k marker body
  local glyph='^[[:space:]]*(>|❯|›)([[:space:] ](.*)|$)'
  local footer='^[[:space:]]*(─{2,}|tab to queue message|esc to interrupt|\? for shortcuts|[0-9]+% context left|[⏵⏸]+)([[:space:]].*)?$'
  local usage='(^|[[:space:]])([0-9]+(\.[0-9]+)?%|\?)/[0-9]+(\.[0-9]+)?[kMG]?([[:space:]]|$)'
  local codex_info='^[[:space:]]*[[:alnum:]._-]+( [[:alnum:]-]+)? · (~|/)[^·]+(· .+)?$'
  # Codex 0.177.4 hides "← for agents · ? for shortcuts" once a draft is typed, leaving either only "⚠ N warnings · f2 to view" or a blank line.
  local codex_shortcuts='^[[:space:]]*(← for agents · \? for shortcuts([[:space:]]+⚠ [0-9]+ warnings? · f2 to view)?|⚠ [0-9]+ warnings? · f2 to view)[[:space:]]*$'
  # Gemini/agy hides "? for shortcuts" once a draft is typed, leaving only the right-aligned "<mode> · Gemini ... · <effort>" line.
  # Empty composers still require "? for shortcuts"; draft footers require a bare mode token (rejecting "esc to interrupt", etc.).
  local gemini_shortcuts='^[[:space:]]*\? for shortcuts[[:space:]]+[[:alnum:]_-]+ · (Gemini|Claude) [^·]+ · [[:alnum:]-]+( · [0-9]+ task\(s\) · /tasks)?[[:space:]]*$'
  local gemini_draft_footer='^[[:space:]]*[[:alnum:]_-]+ · (Gemini|Claude) [^·]+ · [[:alnum:]-]+( · [0-9]+ task\(s\) · /tasks)?[[:space:]]*$'
  local gemini_quota='^[[:space:]]*quota( · [[:alnum:]-]+ [0-9]+%)+[[:space:]]*$'
  local esc=$'\033' sgr color dim_placeholder
  sgr="${esc}\\[[0-9;]*m"
  color='(3[0-9]|9[0-7]|38;(5;[0-9]+|2;[0-9]+;[0-9]+;[0-9]+))'
  dim_placeholder="^(${sgr}|[[:space:]])*›(${sgr}|[[:space:] ])*${esc}\\[(([01]|${color});)*2(;${color})?m(${esc}\\[${color}m|[[:space:] ])*Ask Codex to do anything(${sgr}|[[:space:]])*$"

  mapfile -t L <<< "$raw"
  mapfile -t styled_lines <<< "$styled"
  n=${#L[@]}
  while [ "$n" -gt 0 ] && [ -z "${L[n-1]//[[:space:]]/}" ]; do n=$((n - 1)); done
  layout=
  [[ "$cx" =~ ^(0|[1-9][0-9]*)$ && "$cy" =~ ^(0|[1-9][0-9]*)$ ]] || return 2
  ((cy < ${#L[@]} && cy <= n)) || return 2
  top=$((cy - 1)); bot=$((cy + 1))
  if ((top >= 0 && bot + 2 < n && n <= bot + 5)) &&
     is_pi_rule "${L[top]}" && is_pi_rule "${L[bot]}" &&
     [[ "${L[bot+1]}" =~ ^[[:space:]]*(~|/) && "${L[bot+2]}" =~ $usage ]]; then
    layout=pi
    body=${L[cy]}
    [[ -n "${body//[[:space:]]/}" || "$cx" == 0 ]] || return 2
    draft_state "$body"
    return $?
  fi
  claude_box; k=$?
  [ "$k" = 3 ] || return "$k"
  layout=

  # Locate enclosing horizontal rules around cy so wrapped multi-line drafts inside Codex/Gemini composers are recognized.
  local ftop=-1 fbot=-1 cont body_sp= body_join= gfoot=-1 gem_draft_only=0 ds_rc=2
  for ((k = cy - 1; k >= 0 && cy - k <= 8; k--)); do
    if is_pi_rule "${L[k]}"; then ftop=$k; break; fi
  done
  for ((k = cy + 1; k < n && k - cy <= 8; k++)); do
    if is_pi_rule "${L[k]}"; then fbot=$k; break; fi
  done
  if ((ftop >= 0 && fbot > ftop + 1)) && [[ "${L[ftop+1]}" =~ $glyph ]]; then
    marker=${BASH_REMATCH[1]}
    body=${BASH_REMATCH[3]}
    if [[ "$marker" == '›' && $((fbot + 1)) -lt n && "${L[fbot+1]}" =~ $codex_info ]] &&
       { ((fbot + 2 == n)) || { ((fbot + 3 == n)) && [[ "${L[fbot+2]}" =~ $codex_shortcuts ]]; }; }; then
      layout=codex
      # Styling distinguishes the placeholder from a draft with the same words.
      if ((fbot - ftop == 2 && cy == ftop + 1)) && [[ "$cx" == 2 && "${styled_lines[cy]}" =~ $dim_placeholder ]]; then return 1; fi
    elif [[ "$marker" == '>' && $((n - 2)) -gt fbot && "${L[n-1]}" =~ $gemini_quota ]] &&
         { [[ "${L[n-2]}" =~ $gemini_shortcuts ]] || { [[ "${L[n-2]}" =~ $gemini_draft_footer ]] && gem_draft_only=1; }; }; then
      gfoot=$((n - 2))
      if ((gfoot == fbot + 1)); then
        layout=gemini
      else
        # Allow background-task rows between fbot and an optional rule immediately above the footer.
        local gok=1 glim=$gfoot
        if ((gfoot - 1 > fbot)) && is_pi_rule "${L[gfoot-1]}"; then glim=$((gfoot - 1)); fi
        for ((k = fbot + 1; k < glim; k++)); do
          [[ "${L[k]}" =~ ^[[:space:]]*●[[:space:]] ]] || { gok=0; break; }
        done
        [ "$gok" = 1 ] && layout=gemini
      fi
    fi
    if [[ "$layout" == codex || "$layout" == gemini ]]; then
      if ((fbot - ftop > 2)); then
        body_sp=${body%"${body##*[![:space:]]}"}
        body_join=$body_sp
        for ((k = ftop + 2; k < fbot; k++)); do
          cont=${L[k]}; cont=${cont#  }; cont=${cont%"${cont##*[![:space:]]}"}
          body_sp="$body_sp $cont"
          body_join="$body_join$cont"
        done
        draft_state "$body_sp" "$body_join"
        ds_rc=$?
        if [[ "$layout" == gemini && "$gem_draft_only" == 1 && "$ds_rc" == 1 ]]; then return 2; fi
        return "$ds_rc"
      fi
      [[ -n "${body//[[:space:]]/}" || "$cx" == 2 ]] || return 2
      draft_state "$body"
      ds_rc=$?
      if [[ "$layout" == gemini && "$gem_draft_only" == 1 && "$ds_rc" == 1 ]]; then return 2; fi
      return "$ds_rc"
    fi
  fi

  [[ "${L[cy]}" =~ $glyph ]] || return 2
  marker=${BASH_REMATCH[1]}
  body=${BASH_REMATCH[3]}
  if [ -z "$layout" ]; then
    # A framed Codex or Gemini composer requires its matching footer.
    if [[ "$marker" != '❯' ]] && ((top >= 0)) && is_pi_rule "${L[top]}"; then return 2; fi
    for ((k = bot; k < n; k++)); do
      [[ -z "${L[k]//[[:space:]]/}" || "${L[k]}" =~ $footer ]] || return 2
    done
    layout=prompt:$marker
  fi
  [[ -n "${body//[[:space:]]/}" || "$cx" == 2 ]] || return 2
  draft_state "$body"
}

read_pane() {
  read -r cx cy <<< "$(tmux display-message -p -t "=$s:" '#{cursor_x} #{cursor_y}' 2>/dev/null)"
  styled=$(tmux capture-pane -e -p -t "=$s:" 2>/dev/null) || return 2
  raw=$(sed $'s/\033\\[[0-9;]*m//g' <<< "$styled") || return 1
  pane=$(printf '%s\n' "$raw" | grep -v '^[[:space:]]*$' | tail -12)
  [ -n "$pane" ]
}

has_dialog() { grep -qiE "$DIALOG_RE" <<< "$pane"; }
queue_hint() { tail -4 <<< "$pane" | grep -qi 'tab to queue message'; }

unconfirmed() {
  echo "NOT CONFIRMED for $seat: $1. Check the pane before nudging again." >&2
  return 7
}

submit() {
  local state k=0 key=Enter raw styled pane cx cy expected_layout=$layout layout paste_wait=0.3
  [ "${#msg}" -ge 200 ] && paste_wait=0.8
  tmux send-keys -t "=$s:" -l -- "$msg" || { unconfirmed 'paste command failed'; return; }
  sleep "$paste_wait"
  read_pane && ! has_dialog || { unconfirmed 'pane unreadable or a dialog appeared after paste'; return; }
  box_state; state=$?
  [[ "$state" == 0 && "$layout" == "$expected_layout" ]] || { unconfirmed 'could not verify the pasted draft'; return; }
  tmux send-keys -t "=$s:" Enter || { unconfirmed 'Enter command failed'; return; }
  sleep 0.6
  while :; do
    read_pane && ! has_dialog || { unconfirmed 'pane unreadable or a dialog appeared after submission'; return; }
    box_state; state=$?
    [[ "$layout" == "$expected_layout" ]] || { unconfirmed 'composer layout changed'; return; }
    case "$state" in
      1) break ;;
      2) unconfirmed 'no verifiable composer state after submission'; return ;;
    esac
    if [ "$key" = Tab ]; then
      echo "TYPED BUT NOT SUBMITTED to $seat: the draft is still in the composer after Tab"
      return 8
    fi
    if queue_hint; then
      key=Tab
    else
      if [ "$k" -ge 2 ]; then
        echo "TYPED BUT NOT SUBMITTED to $seat: the draft is still in the composer after Enter"
        return 8
      fi
      sleep 1
      read_pane && ! has_dialog || { unconfirmed 'pane unreadable or a dialog appeared before retry'; return; }
      box_state; state=$?
      [[ "$layout" == "$expected_layout" ]] || { unconfirmed 'composer layout changed before retry'; return; }
      case "$state" in
        1) break ;;
        2) unconfirmed 'no verifiable composer state before retry'; return ;;
      esac
      if queue_hint; then key=Tab; else k=$((k + 1)); fi
    fi
    tmux send-keys -t "=$s:" "$key" || { unconfirmed "$key command failed"; return; }
    sleep 0.8
  done
  if [ "$key" = Tab ]; then echo "sent to $seat (queued with Tab)"
  elif [ "$k" -gt 0 ]; then echo "sent to $seat (Enter repeated $k times)"
  else echo "sent to $seat"; fi
}

NUDGE_LOCK_DIR=${NUDGE_LOCK_DIR:-${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID}
NUDGE_LOCK_WAIT_S=${NUDGE_LOCK_WAIT_S:-30}
if [ "${NUDGE_LOCK_HELD:-}" != "$S" ]; then
  mkdir -p -m 700 "$NUDGE_LOCK_DIR" && exec 9>>"$NUDGE_LOCK_DIR/nudge-$S.lock" && flock -w "$NUDGE_LOCK_WAIT_S" 9 || {
    echo "NOT SENT to $S: another nudge to it holds $NUDGE_LOCK_DIR/nudge-$S.lock"; exit 6;
  }
fi
s=$S seat=$S msg=$MSG
read_pane || {
  [ "$?" = 2 ] && { echo "no pane $S"; exit 2; }
  echo "NOT SENT to $seat: its pane could not be read"; exit 6;
}
if has_dialog; then
  echo "NOT SENT to $S: a dialog is showing"; exit 3
fi
if grep -qiE "$BUSY_RE" <<< "$pane"; then echo "NOT SENT to $seat: it is busy"; exit 6; fi
box_state
[ "$?" = 1 ] || { echo "NOT SENT to $S: no supported empty composer in its pane"; exit 6; }
submit
