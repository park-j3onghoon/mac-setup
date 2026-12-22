## Principles

- Repository convention first: the working repository's convention wins over every rule here: its CLAUDE.md or AGENTS.md, its rules files, `~/.claude/lib/{repository name}-rules.md` when it exists, and the established form of sibling code. For comments and docstrings in a personal project, only its written rules and lint settings win over `~/.claude/lib/coding/comments.md`; comments in sibling code do not. Before reusing a workaround from sibling code, verify that the same constraint applies at the new call site.
- Simple Design: Read `~/Downloads/Obsidian Vault/Simple Design.md` and apply its checklist. Remove duplication as sections 1 and 3 specify and merge nonessential distinctions. When removing duplication requires a new function or other syntax, choose the solution that adds the fewest elements. If a design rule adds avoidable complexity or defeats the task's goal, choose the simpler option, name the rule you set aside, and ask the user only for system- or data-level decisions (`~/.claude/lib/work-style.md` 묻는 것과 정하는 것 절).
- Tool and library choice: when choosing tools, services or a technology stack, read `~/.claude/lib/work-style.md` and apply 도구와 기술 선택. For library choices, read `~/.claude/lib/coding/design.md` and apply Library choice.
- One owner per business decision: the domain holds business rules, use cases and services hold the flow, and repositories, gateways and callers store, transform or forward.
- Change by addition: at an established extension boundary, add a strategy, event handler or adapter and wire it in the composition root; otherwise keep the edit inside the module that owns the decision.
- External system seam: isolate provider-specific calls, values and errors at the integration boundary. Reuse a module that already provides the consumer's contract. Add an interface type over it when two implementations must coexist.
- Build on verified behaviour: before designing on or relying on another system, a repository, the DB schema or a library, read its code or DDL and look at its real data.
- Checks on every path: put each check where it covers every path that can violate its condition. Trust the result while the guarantee holds. Retain independent controls at boundaries with their own failure modes, such as a unique constraint against concurrent writes.
- Invalid values unrepresentable: shape types and schema constraints so a wrong value cannot enter (an enum over a free string, NOT NULL, UNIQUE, CHECK).
- Reversible steps: split a change so each step rolls back on its own, schema and code separately.
- Queryable storage: store values in shapes a query can analyse later (typed columns and enums rather than free text, a map or a JSON union).

## Rule files

When two rules conflict, a rule in a stack file (`*-python.md`, `*-frontend.md`, `*-proto.md`) wins over the general rule it narrows; otherwise the one listed higher wins: first by the file order below, then by the order inside a file.

- `~/.claude/lib/coding/process.md`: proposing a change, following existing patterns, verifying another system before compensating for it, file state, moves and builds, slices and commits, the final review
- `~/.claude/lib/coding/architecture.md`: layers and dependency direction, the composition root and utils, entrypoints, use cases, command and event handlers, the unit of work, services, command or query use cases, CQRS read models, ports and adapters
- `~/.claude/lib/coding/domain.md`: aggregates, domain events, value objects, entities and factory methods, external identifiers, state and transitions, the validation ladder
- `~/.claude/lib/coding/types.md`: enums and booleans, constrained types, behavioural fields in inputs and results, parsing and encoding structured data
- `~/.claude/lib/coding/design.md`: scope, one source of truth, the server deciding, abstraction and extraction, reusing existing code and models, library choice, official ways, optimization and concurrency
- `~/.claude/lib/coding/tests.md`: tests, every bug fix (including reviews where no test file changed), verification before commit and before deploy
- `~/.claude/lib/coding/errors.md`: handling only what can happen, trusting contracts, exceptions, failure aggregation, error messages, errors in async handlers, timeouts on calls to other systems
- `~/.claude/lib/coding/functions.md`: function units, local variables, branches, writing or splitting functions and methods
- `~/.claude/lib/coding/file-layout.md`: imports, constants and function order inside a file
- `~/.claude/lib/coding/comments.md`: comments and docstrings
- `~/.claude/lib/coding/naming.md`: names and terms
- `~/.claude/lib/coding/db.md`: MySQL column types, charset and order, counters, `updated_at`, transactions and locks
- `~/.claude/lib/coding/repositories.md`: repository return types, mapping and saving, pagination, dates, normalized values
- `~/.claude/lib/coding/api.md`: HTTP responses, proto contracts, partial updates, request DTO defaults, OpenAPI docs
- `~/.claude/lib/coding/ui.md`: frontend screens: framework defaults, URL state and links, copy, components and forms, CSS layout
