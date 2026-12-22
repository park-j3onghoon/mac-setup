#!/usr/bin/env bash
# 설치·포인터·frontmatter 검사. 사용: bash scripts/verify.sh  (문제가 있으면 exit 1)

set -uo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
fail=0
note() { echo "  $*"; }

echo "== 1. 깨진 심링크"
for d in "$HOME/.claude" "$HOME/.claude/skills" "$HOME/.codex" "$HOME/.codex/skills" "$HOME/.claude/lib"; do
  [ -d "$d" ] || continue
  while IFS= read -r l; do
    note "DANGLING $l -> $(readlink "$l")"; fail=1
  done < <(find "$d" -maxdepth 1 -type l ! -exec test -e {} \; -print 2>/dev/null)
done
[ "$fail" -eq 0 ] && note "없음"

echo "== 1b. ~/.claude 최상위 .md"
top=0
for f in "$HOME"/.claude/*.md "$repo/claude"/*.md "$repo/private/claude"/*.md; do
  [ -e "$f" ] || [ -L "$f" ] || continue
  [ "${f##*/}" = CLAUDE.md ] && continue
  note "CLAUDE.md 밖 최상위 .md(claude/lib로 옮긴다): $f"; top=$((top+1)); fail=1
done
[ "$top" -eq 0 ] && note "CLAUDE.md 하나"

echo "== 2. 규칙 표기, 절 포인터, SKILL.md 머리말"
python3 "$repo/scripts/check-text.py" || fail=1

# 규칙 포인터는 에이전트가 읽는 지침과 스킬에서 검사한다.
rules=("$repo/claude/CLAUDE.md" "$repo/claude/lib" "$repo/claude/skills"
       "$repo/private/claude/lib" "$repo/private/claude/skills" "$repo/private/claude/instructions")

echo "== 2b. 공개 스킬 README 링크와 설명"
ruby -ryaml - "$repo" <<'RUBY' || fail=1
Dir.chdir(ARGV.fetch(0))
skills = Dir.glob("claude/skills/*/*/SKILL.md")
abort "공개 SKILL.md를 찾을 수 없습니다" if skills.empty?

errors = []
skills.each do |skill|
  frontmatter = File.read(skill)[/\A---\r?\n(.*?)^---[ \t]*\r?$/m, 1]
  description = YAML.safe_load(frontmatter).fetch("description").strip
  directory = File.dirname(skill)
  bucket = File.join(File.dirname(directory), "README.md")
  bucket_link = "./#{File.basename(directory)}/SKILL.md"

  table_row = /^\s*\|\s*\[[^\]]+\]\(#{Regexp.escape(skill)}\)\s*\|\s*(.*?)\s*\|\s*$/
  list_item = /^\s*-\s+\[[^\]]+\]\(#{Regexp.escape(bucket_link)}\):\s*(.*?)\s*$/
  table_description = description.gsub("|") { "\\|" }
  [["README.md", table_row, table_description], [bucket, list_item, description]].each do |path, entry, expected|
    actual = File.readlines(path).map { |line| line[entry, 1] }.compact
    errors << "#{path}: #{skill} 링크와 description을 확인하세요" unless actual == [expected]
  end
end

abort errors.join("\n") unless errors.empty?
puts "  공개 스킬 #{skills.size}개 README 링크와 설명 일치"
RUBY

echo "== 3. 포인터 경로 해소 (백틱 안의 ~/ · /Users 경로)"
missing=0
while IFS= read -r f; do
  while IFS= read -r p; do
    case "$p" in *'{'*|*'*'*|*'<'*|*' '*|*'…'*|*'|'*) continue;; esac
    exp="${p/#\~/$HOME}"
    [ -e "$exp" ] || { note "MISSING $exp  ($f)"; missing=$((missing+1)); fail=1; }
  done < <(grep -oE '`(~/|/Users/teddy\.park/)[^`]*`' "$f" | tr -d '`' | sort -u)
done < <(find "${rules[@]}" -name '*.md' 2>/dev/null | grep -vE '/plans/')
[ "$missing" -eq 0 ] && note "모두 존재"

echo "== 3b. 포인터 표기 (/Users/…/.claude 대신 ~/.claude)"
abs=0
while IFS= read -r hit; do
  note "${hit#$repo/}"; abs=$((abs+1)); fail=1
done < <(grep -rnoE '`/Users/[^/`]+/\.claude/[^`]*`' "${rules[@]}" --include='*.md' 2>/dev/null)
[ "$abs" -eq 0 ] && note "없음"

echo "== 3c. .html 틀의 ~/.claude 경로 해소"
hm=0
while IFS= read -r f; do
  while IFS= read -r p; do
    case "$p" in *'{'*|*'*'*) continue;; esac
    [ -e "${p/#\~/$HOME}" ] || { note "MISSING $p  ($f)"; hm=$((hm+1)); fail=1; }
  done < <(grep -oE '~/\.claude/[A-Za-z0-9_./{}*-]*[A-Za-z0-9_/}*-]' "$f" | sort -u)
done < <(find "${rules[@]}" -name '*.html' 2>/dev/null)
[ "$hm" -eq 0 ] && note "모두 존재"

echo "== 4. JSON 유효성"
for j in "$repo/claude/settings.json" "$repo/codex/hooks.json"; do
  jq -e . "$j" >/dev/null 2>&1 && note "OK $j" || { note "INVALID $j"; fail=1; }
done

echo "== 5. 훅 존재"
jq -e '.hooks.PreToolUse[] | select(.matcher=="Bash")' "$repo/claude/settings.json" >/dev/null 2>&1 \
  && note "Bash 훅 있음" || { note "Bash 훅 없음"; fail=1; }
jq -e '.hooks.PreToolUse[] | select(.matcher=="ExitPlanMode")' "$repo/claude/settings.json" >/dev/null 2>&1 \
  && note "plan 훅 있음" || { note "plan 훅 없음"; fail=1; }

echo "== 6. 회사 트리 git 미추적"
tracked=$(git -C "$repo" ls-files private | head -3)
if [ -n "$tracked" ]; then
  note "private 트리가 git 에 추적되고 있습니다(공개 레포):"; echo "$tracked" | sed 's/^/    /'; fail=1
else
  note "private/ 추적 0건"
fi

echo "== 7. 항상 로드되는 파일 크기"
for f in "$HOME/.claude/CLAUDE.md"; do
  [ -e "$f" ] && note "$(wc -c <"$f" | tr -d ' ') bytes  $f"
done

echo "== 8. Claude/Codex 공용 스킬 연결"
python3 "$HOME/git/mac-setup/scripts/sync-codex-skills.py" --check || fail=1

[ "$fail" -eq 0 ] && { echo "PASS"; exit 0; }
echo "FAIL"; exit 1
