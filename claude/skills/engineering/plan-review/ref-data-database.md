## 스키마 설계
- 정규화 수준 선택 근거
- 필드 타입 (금액 → Decimal, 수량 → PositiveIntegerField)
- nullable 필드의 비즈니스 근거 (None = "미입력"인지 "해당없음"인지)
- 엔티티 vs 값 객체 구분: `~/.claude/lib/coding/domain.md`를 Read하고 Entities and values 절로 판단한다

## 마이그레이션
- Django 모델 스키마·DB enum 변경은 `~/.claude/lib/coding/db.md`의 Schema changes를 Read하고 적용한다. 그 밖에 마이그레이션 파일이 필요한 변경은 별도 PR로 계획한다.
- 스키마를 먼저 배포하는 구간에 이전 버전 코드의 읽기와 쓰기가 새 스키마에서 동작하는지 대조한다.
- 테이블 ALTER가 배포 중 읽기나 쓰기를 막을 수 있으면 테이블 크기와 DB가 지원하는 DDL 방식을 확인해 온라인 DDL이나 pt-online-schema-change가 필요한지 판단한다.
- 데이터 마이그레이션과 스키마 마이그레이션 분리

## 쿼리 최적화
- 필요한 컬럼만 조회 (values/values_list, only/defer)
- JOIN 순서를 바꾸면 매칭되는 행이 없는 입력과 여러 행이 매칭되는 입력에서 기대한 행이 남는지 확인한다. GROUP BY나 DISTINCT를 쓰면 묶거나 중복을 없애는 컬럼을 요구한 집계 단위와 대조한다. 1:N JOIN 뒤 건수를 세면 한 행에 여러 행이 연결되는 예로 기대 건수와 쿼리의 집계 건수를 비교한다.
- 서브쿼리나 JOIN을 택한 근거를 확인한다. JOIN 순서나 인덱스 사용 여부에 따라 성능 판단이 달라지면 EXPLAIN으로 확인할 쿼리와 그 판단 근거를 계획에 적는다.
- ORM annotate ↔ dataclass 필드명, SELECT ↔ INSERT 컬럼 동기화

## 인덱싱
- 새 WHERE/ORDER BY 조건에 인덱스 존재 여부
- 복합 인덱스 컬럼 순서 (카디널리티 높은 것 먼저)
- 불필요한 인덱스 식별 (조회 쿼리가 쓰지 않는 인덱스)
