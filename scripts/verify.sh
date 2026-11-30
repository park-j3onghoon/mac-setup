#!/usr/bin/env bash
# 설치·포인터·frontmatter 검사. 사용: bash scripts/verify.sh  (문제가 있으면 exit 1)

set -uo pipefail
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
for f in "$HOME"/.claude/*.md "$HOME/git/mac-setup/claude"/*.md "$HOME/git/mac-setup/private/claude"/*.md; do
  [ -e "$f" ] || [ -L "$f" ] || continue
  [ "${f##*/}" = CLAUDE.md ] && continue
  note "CLAUDE.md 밖 최상위 .md: $f"; top=$((top+1)); fail=1
done
[ "$top" -eq 0 ] && note "CLAUDE.md 하나"

echo "== 2. SKILL.md frontmatter"
while IFS= read -r f; do
  head=$(awk 'NR>1 && /^---/{exit} NR>1{print}' "$f")
  grep -q '^name:' <<<"$head"        || { note "name 없음: $f"; fail=1; }
  grep -q '^description:' <<<"$head" || { note "description 없음: $f"; fail=1; }
  grep -q '^disable-model-invocation:' <<<"$head" && { note "disable-model-invocation 잔존(모든 스킬은 AI가 고른다): $f"; fail=1; }
  if grep -q '^user-invocable:' <<<"$head" && ! grep -qE '^user-invocable: (true|false)$' <<<"$head"; then
    note "user-invocable 은 true/false: $f"; fail=1
  fi
  grep -qE '^argument-hint: *[^" ]' <<<"$head" && { note "argument-hint 값에 큰따옴표 없음: $f"; fail=1; }
  grep -q '^version:' <<<"$head"     && { note "version 잔존: $f"; fail=1; }
  grep -q '^context:' <<<"$head"     && { note "context 잔존: $f"; fail=1; }
  # allowed-tools 는 전역 allow 에 없는 도구를 그 스킬 범위에서만 열 때만 쓴다. 비공개 스킬은 install.sh 가 링크하는 비공개 settings.json 과 대조한다.
  case "$f" in "$HOME/git/mac-setup/private/"*) allow="$HOME/git/mac-setup/private/claude/settings.json";; *) allow="$HOME/git/mac-setup/claude/settings.json";; esac
  while IFS= read -r t; do
    jq -e --arg t "$t" '.permissions.allow | index($t)' \
      "$allow" >/dev/null 2>&1 \
      && { note "allowed-tools 가 전역 allow 와 중복: $t  ($f)"; fail=1; }
  done < <(sed -n '/^allowed-tools:/,/^[a-z-]*:/p' <<<"$head" | grep -oE '^\s*-\s*\S+' | sed 's/^[[:space:]]*-[[:space:]]*//')
done < <(find "$HOME/git/mac-setup/claude/skills" "$HOME/git/mac-setup/private/claude/skills" -maxdepth 3 -name SKILL.md 2>/dev/null)

echo "== 2b. em-dash (answer-style 「문장부호」)"
em=0
while IFS= read -r f; do
  n=$(grep -o '—' "$f" | wc -l | tr -d ' ')
  [ "$n" -gt 0 ] && { note "$n 건  ${f#$HOME/git/mac-setup/}"; em=$((em+n)); fail=1; }
done < <(find "$HOME/git/mac-setup/claude" "$HOME/git/mac-setup/private" \
           \( -name '*.md' -o -name '*.sh' -o -name '*.py' -o -name '*.html' \) 2>/dev/null \
         | grep -vE 'lib/answer-style\.md')
[ "$em" -eq 0 ] && note "없음"

# 2c·2d는 skill-writing.md가 닿는 규칙 파일만 본다(도구 README·분석 기록은 뺀다).
rules=("$HOME/git/mac-setup/claude/CLAUDE.md" "$HOME/git/mac-setup/claude/lib" "$HOME/git/mac-setup/claude/skills"
       "$HOME/git/mac-setup/private/claude/lib" "$HOME/git/mac-setup/private/claude/skills" "$HOME/git/mac-setup/private/claude/instructions")

echo "== 2c. 완료 줄 표기 (→ 완료:)"
lbl=0
while IFS= read -r hit; do
  note "${hit#$HOME/git/mac-setup/}"; lbl=$((lbl+1)); fail=1
done < <(grep -rnE '^[[:space:]]*완료( 기준| 조건)?[[:space:]]*[:=]' "${rules[@]}" --include='*.md' --include='*.html' 2>/dev/null)
[ "$lbl" -eq 0 ] && note "없음"

echo "== 2d. 장식 기호 (§ · 「」 · ①ⓐ)"
dec=0
while IFS= read -r hit; do
  note "${hit#$HOME/git/mac-setup/}"; dec=$((dec+1)); fail=1
done < <(grep -rnE '§|「|」|①|②|③|④|⑤|ⓐ|ⓑ|ⓒ' "${rules[@]}" --include='*.md' --include='*.html' 2>/dev/null \
           | grep -v '/lib/skill-writing\.md:')
[ "$dec" -eq 0 ] && note "없음"

echo "== 2e. 공개 스킬 README 링크와 설명"
ruby -ryaml - "$HOME/git/mac-setup" <<'RUBY' || fail=1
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
done < <(find "$HOME/git/mac-setup/claude" "$HOME/git/mac-setup/private" -name '*.md' 2>/dev/null | grep -vE '/plans/')
[ "$missing" -eq 0 ] && note "모두 존재"

echo "== 3b. 포인터 표기 (/Users/…/.claude 대신 ~/.claude)"
abs=0
while IFS= read -r hit; do
  note "${hit#$HOME/git/mac-setup/}"; abs=$((abs+1)); fail=1
done < <(grep -rnoE '`/Users/[^/`]+/\.claude/[^`]*`' "$HOME/git/mac-setup/claude" "$HOME/git/mac-setup/private/claude" --include='*.md' 2>/dev/null)
[ "$abs" -eq 0 ] && note "없음"

echo "== 3c. .html 틀의 ~/.claude 경로 해소"
hm=0
while IFS= read -r f; do
  while IFS= read -r p; do
    case "$p" in *'{'*|*'*'*) continue;; esac
    [ -e "${p/#\~/$HOME}" ] || { note "MISSING $p  ($f)"; hm=$((hm+1)); fail=1; }
  done < <(grep -oE '~/\.claude/[A-Za-z0-9_./{}*-]*[A-Za-z0-9_/}*-]' "$f" | sort -u)
done < <(find "$HOME/git/mac-setup/claude" "$HOME/git/mac-setup/private/claude" -name '*.html' 2>/dev/null)
[ "$hm" -eq 0 ] && note "모두 존재"

echo "== 4. JSON 유효성"
for j in "$HOME/git/mac-setup/claude/settings.json" "$HOME/git/mac-setup/codex/hooks.json"; do
  jq -e . "$j" >/dev/null 2>&1 && note "OK $j" || { note "INVALID $j"; fail=1; }
done

echo "== 5. 훅 존재"
jq -e '.hooks.PreToolUse[] | select(.matcher=="Bash")' "$HOME/git/mac-setup/claude/settings.json" >/dev/null 2>&1 \
  && note "push/PR 훅 있음" || { note "push/PR 훅 없음"; fail=1; }
jq -e '.hooks.PreToolUse[] | select(.matcher=="ExitPlanMode")' "$HOME/git/mac-setup/claude/settings.json" >/dev/null 2>&1 \
  && note "plan 훅 있음" || { note "plan 훅 없음"; fail=1; }

echo "== 6. 회사 트리 git 미추적"
tracked=$(git -C "$HOME/git/mac-setup" ls-files private | head -3)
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
