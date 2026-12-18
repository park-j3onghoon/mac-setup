구현 리뷰는 diff에 있는 파일로, 계획 리뷰는 추가하거나 바꿀 파일로 언어를 골라 해당 모듈을 Read한다.

- `.py` 파일이 있으면 `~/.claude/lib/review/language/python.md`
- `.go` 파일이 있으면 `~/.claude/lib/review/language/go.md`
- `.kt`·`.kts` 파일이 있으면 `~/.claude/lib/review/language/kotlin.md`
- `.js`·`.jsx`·`.ts`·`.tsx`·`.vue` 파일이 있으면 `~/.claude/lib/review/language/frontend.md`

## 출력 형식

구현 diff의 언어별 리뷰 결과는 아래 형식으로 쓴다. 계획 리뷰는 계획의 발견 형식을 따른다.

```
### [언어]: [PASS / N건 발견]
- [CRITICAL/INFO] file:line · 설명
```
해당 언어 파일이 diff에 없으면: `[언어]: 해당 없음 (변경된 파일 없음)`
