"""Explore a finite product model and print its diagram and shortest counterexamples."""

from collections import deque


def diagram_text(text):
    return "".join(
        f"#{ord(char)};" if char in '"#&<>|`' else char
        for char in " ".join(text.split())
    )


def check(initial, steps, label, invariants, *, max_states=200):
    """Return 0 for a complete traversal, 1 for violations, 2 for a partial graph."""
    if max_states < 1:
        raise ValueError("max_states must be positive")
    ids = {initial: "s0"}
    parents = {}
    queue = deque([initial])
    edges = {}
    failures = {}
    truncated = False
    while queue:
        state = queue.popleft()
        for rule, holds in invariants.items():
            if rule not in failures and not holds(state):
                failures[rule] = state
        for event, target in steps(state):
            if target not in ids:
                if len(ids) >= max_states:
                    truncated = True
                    continue
                ids[target] = f"s{len(ids)}"
                parents[target] = (state, event)
                queue.append(target)
            edges[ids[state], event, ids[target]] = None

    print("```mermaid\nflowchart LR\n    start((시작)) --> s0")
    counterexamples = set(failures.values())
    for state, node in ids.items():
        caption = diagram_text(label(state))
        if state in counterexamples:
            print(f'    {node}[["{caption} (규칙 위반)"]]')
        else:
            print(f'    {node}["{caption}"]')
    for source, event, target in edges:
        print(f'    {source} -->|"{diagram_text(event)}"| {target}')
    print("```")
    print(f"탐색한 상태 {len(ids)}개, 전이 {len(edges)}개.")
    if truncated:
        print(f"상태 한도 {max_states}개에서 탐색이 잘렸습니다. 그림은 확인한 범위입니다.")
    if not invariants:
        print("지정한 검사 조건이 없습니다.")
    for rule in invariants:
        if rule in failures:
            state = failures[rule]
            path = [label(state)]
            while state in parents:
                state, event = parents[state]
                path.extend([event, label(state)])
            print(f"- 위반 | {rule} | {' → '.join(reversed(path))}")
        else:
            result = "미완료" if truncated else "모델 내 통과"
            print(f"- {result} | {rule}")
    if truncated:
        return 2
    return 1 if failures else 0
