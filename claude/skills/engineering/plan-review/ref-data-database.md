## 스키마 설계
- 정규화 수준 선택 근거
- 필드 타입 (금액 → Decimal, 수량 → PositiveIntegerField)
- nullable 필드의 비즈니스 근거 (None = "미입력"인지 "해당없음"인지)
- 엔티티 vs 값 객체 구분: `~/.claude/lib/coding/domain.md`를 Read하고 Entities and values 절로 판단한다

## 마이그레이션
- Django 모델 스키마·DB enum 변경은 `~/.claude/lib/coding/db.md`의 Schema changes를 Read하고 적용한다. 그 밖에 마이그레이션 파일이 필요한 변경은 별도 PR로 계획한다.
- 테이블 ALTER가 배포 중 읽기나 쓰기를 막을 수 있으면 테이블 크기와 DB가 지원하는 DDL 방식을 확인해 온라인 DDL이나 pt-online-schema-change가 필요한지 판단한다.
- 데이터 마이그레이션과 스키마 마이그레이션 분리

## 쿼리 최적화
- 필요한 컬럼만 조회 (values/values_list, only/defer)
- JOIN과 집계, SELECT와 INSERT 컬럼은 `~/.claude/lib/review/code.md`의 정확성 절과 계약 일관성 절을, 복합 인덱스 컬럼 순서는 `~/.claude/lib/review/perspectives.md`의 데이터베이스·스키마 절을 Read하고 해당 항목으로 판정한다.
- 서브쿼리나 JOIN을 택한 근거를 확인한다. JOIN 순서나 인덱스 사용 여부에 따라 성능 판단이 달라지면 EXPLAIN으로 확인할 쿼리와 그 판단 근거를 계획에 적는다.

## 인덱싱
- 새 WHERE/ORDER BY 조건에 인덱스 존재 여부
- 불필요한 인덱스 식별 (조회 쿼리가 쓰지 않는 인덱스)
