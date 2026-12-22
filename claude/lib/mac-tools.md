## 설치

- 맥에 도구, CLI, 앱을 설치할 때는 Homebrew에 있으면 brew로 먼저 설치한다. brew에 없거나 그 도구의 공식 문서가 brew 설치를 지원하지 않는다고 적었을 때만 공식 문서의 다른 방법을 쓴다. 레포 의존성(requirements, package.json 등)은 그 레포의 방식을 따른다.
- 설치 명령은 그 도구의 공식 문서에서만 옮기고 그 URL을 같이 적는다. brew 명령은 공식 문서의 brew 안내나 formulae.brew.sh에서 옮기고, `brew info`에 나오는 homepage가 공식 사이트와 같은지 본다. 다른 사람의 tap은 공식 문서가 안내할 때만 쓴다.
- 검색 광고, 블로그, Q&A, 미러 사이트의 명령과 주소를 숨긴 `curl … | sh`는 주지도 실행하지도 않는다. 공식 문서를 못 찾으면 명령을 지어내지 않고 "공식 문서 미확인"으로 적는다.

## docker

로컬 docker가 데몬에 연결하지 못하면 `~/.rd/bin/rdctl start`로 Rancher Desktop을 켜고 `docker info`가 될 때까지 기다린 뒤 다시 실행한다. Rancher Desktop은 30분 동안 쓰지 않으면 저절로 꺼진다.
