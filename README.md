설계 문서를 담은 obsidian 볼트이다.
코드베이스는 https://github.com/pre-skala-hack2026/team14 에 있다.
로컬 경로는 `/Users/taeyunkim/Library/Mobile Documents/com~apple~CloudDocs/Workspaces/team14`이다.
원래 저장소가 닫혀서 개인 GitHub에 사본을 올렸다: https://github.com/TaeYun240203/team14
지금까지 무엇을 배포했고 무엇이 남았는지는 [[작업 현황 - 2026-11-28]]에 있다.

# 배포된 서버로 확인하기

김태윤 님이 자기 맥에서, 이미 클러스터에 떠 있는 서버를 대상으로 확인하는 순서다. 서버를 따로 띄우거나 가짜 상대를 쓸 필요는 없다.

## 준비

- **판교캠퍼스 망에 붙는다.** 서비스 주소 `https://hack2026-team14.pre-skala.com`은 캠퍼스 망에서만 열린다. LTE나 집에서는 403이나 연결 시간 초과가 난다.
- **`team14`의 `main`을 받는다.** 지금 배포된 코드는 `6c62267`이다.
- **토큰을 남기지 않는다.** 로그인으로 받은 `access_token`은 이 볼트, 채팅, PR에 붙이지 않는다.

## 앱으로 확인하기

1. `ios/Local.example.xcconfig`(맥 앱은 `desktop/Local.example.xcconfig`)를 같은 폴더에 `Local.xcconfig`로 복사한다. 기본값이 이미 공개 주소를 가리키므로 고칠 칸은 없다.
2. Xcode로 빌드해 실행하고 이름 로그인을 한다.
3. 아래 표의 순서로 본다.

| 확인 | 기대 결과 |
| --- | --- |
| 채팅에 한 마디 보내기 | 몇 초 안에 mr.skala 답장이 온다 |
| 볼트 화면에서 사이트 하나 저장 | 목록에 사이트와 칸 이름만 보이고 값은 보이지 않는다 |
| 모니터 패널 열기 | 잠깐 "준비 중"이 보인 뒤 워크스페이스 화면이 뜬다 |
| 터미널 패널 열기 | 워크스페이스 셸 출력이 보인다 |
| 앱을 내렸다가 다시 올리기 | 화면이 끊기지 않는다. 서버는 `connected`로 답하고 실행기를 다시 띄우지 않는다 |
| 채팅으로 "the-internet.herokuapp.com 로그인 페이지에 로그인하고 안내 문구를 알려 줘" | 볼트에 그 사이트(`https://the-internet.herokuapp.com`)의 시험 계정을 넣어 두었다면 mr.skala가 "secure area" 문구를 전한다. 시험 계정은 그 사이트의 로그인 페이지에 공개돼 있다 |

## HTTP로 확인하기

앱 없이 터미널의 HTTP 도구로도 같은 것을 볼 수 있다. 바탕 주소는 `https://hack2026-team14.pre-skala.com`이다. `Bearer`는 로그인으로 받은 `access_token`, `X-User-Id`는 함께 받은 `user_id`다.

| 순서 | 요청 | 헤더 | 본문 | 기대 결과 |
| --- | --- | --- | --- | --- |
| 1 | `GET /api/health` | 없음 | 없음 | 200 |
| 2 | `POST /api/auth/dev` | `Content-Type: application/json` | `{"name": "태윤 확인"}` | 200. `access_token`과 `user_id`(`u_<숫자>`)를 받는다 |
| 3 | `GET /api/me` | `Authorization: Bearer` | 없음 | 200. `user_id`가 2와 같다 |
| 4 | `POST /chat/v1/messages` | `Authorization: Bearer` | `{"text": "지금 몇 시야?", "client_id": "taeyun-1"}` | 201 |
| 5 | `GET /chat/v1/messages` (4에서 몇 초 뒤) | `Authorization: Bearer` | 없음 | `role`이 `agent`인 답장이 있다 |
| 6 | `GET /harness/v1/schedules` | `Authorization: Bearer` | 없음 | 200 |
| 7 | `PUT /vault/v1/items` | `Authorization: Bearer`, `X-User-Id` | `{"site": "https://the-internet.herokuapp.com", "kind": "login", "label": "확인용", "values": {"username": "<공개 시험 계정>", "password": "<공개 시험 비밀번호>"}}` | 200. 응답에 `fields`만 있고 값은 없다 |
| 8 | `GET /vault/v1/items` | `Authorization: Bearer`, `X-User-Id` | 없음 | 7의 항목이 값 없이 보인다 |
| 9 | `POST /workspace/v1/seat` | `Authorization: Bearer`, `X-User-Id` | 없음 | 200 `{"status": "created"}` |
| 10 | 9를 한 번 더 | 같음 | 없음 | 200 `{"status": "connected"}` |
| 11 | `POST /workspace/v1/tickets` | `Authorization: Bearer`, `X-User-Id`, `Content-Type: application/json` | `{"for": "screen"}` | 200. 30초짜리 일회용 표를 받는다 |
| 12 | `DELETE /vault/v1/items/{id}` (7의 `id`) | `Authorization: Bearer`, `X-User-Id` | 없음 | 204 |

## 응답이 이상할 때

| 응답 | 뜻 | 할 일 |
| --- | --- | --- |
| 403 또는 연결 시간 초과 | 캠퍼스 망이 아니다 | 캠퍼스 와이파이로 바꾼다 |
| 401 | 토큰이 없거나 만료됐다. 또는 `X-User-Id`가 토큰의 유저와 다르다 | 2번부터 다시 로그인하고, 받은 `user_id`를 그대로 넣는다 |
| 400 | `X-User-Id`가 빠졌다 | 2번에서 받은 `user_id`를 넣는다 |
| 503 `workspace_starting` | 자리를 만드는 중이다 | 2초 뒤 다시 묻는다 |
| 503 `workspace_full` | 자리 5개가 모두 찼다 | 시험용 로그인을 더 만들지 말고 운영 담당(최상혁)에게 알린다 |
| 503 `workspace_unavailable` | 워크스페이스가 다시 뜨는 중이다 | 1분쯤 뒤 다시 묻는다 |
| 채팅 답장이 오지 않음 | 하네스나 모델 쪽 문제 | 보낸 시각을 적어 최상혁에게 알린다 |

## 확인할 때 지킬 것

- 이름 로그인은 부를 때마다 새 유저를 만들고, 워크스페이스 자리는 5개뿐이다. 확인은 한 번 로그인한 유저로 끝까지 한다.
- 볼트에는 공개 시험 계정만 넣는다. 실제 계정이나 카드 값은 넣지 않는다.
- 클러스터 로그까지 보려면 팀 kubeconfig가 필요하다. 필요하면 최상혁에게 요청한다.

# 팀 합의와 GitHub 작업 방식

- **`main`은 마지막으로 합의한 문서 버전이다.** 편집은 최신 `origin/main`에서 만든 자신의 브랜치에서 한다.
- 수정 사항을 자기 브랜치에 커밋하고 푸시한 뒤, `main`을 대상으로 PR을 열어 제안한다. PR에 바꾼 내용과 이유, 논의할 점을 적는다.
- **PR 설명 맨 위에 "봐주셔야 할 분" 섹션을 둔다.** 그 변경을 확인해야 하는 팀원을 적는다.
- **봐주셔야 할 분은 GitHub 리뷰로 답한다.** 고칠 것이 있으면 Request changes로, 없으면 Approve로 리뷰를 단다.
- 리뷰에서 나온 의견은 같은 브랜치에서 반영한다. **봐주셔야 할 분이 모두 Approve하면 Create a merge commit으로 병합한다.**
- `main`에 직접 푸시하지 않는다. 에이전트도 문서 변경은 브랜치와 PR로 제안하며, 봐주셔야 할 분이 모두 Approve하기 전에는 PR을 병합하지 않는다.
- 팀원은 병합 뒤 로컬의 `main`을 최신 상태로 갱신한다. Obsidian에서는 이 Git 작업 폴더를 볼트로 연다. 이 저장소는 대회용 결과물 저장소와 별개다.
