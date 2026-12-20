/* AI 아바타 토크 — 기본 서비스워커 (폰 홈 화면 설치 요건 충족용)
 * 모든 요청은 네트워크로 그대로 통과(fetch passthrough)시킨다.
 * 대화·음성·아바타 이미지는 항상 최신 상태로 서버에서 받아온다.
 */
self.addEventListener('install', function (event) {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', function (event) {
  // fetch 패스스루: 가로채지 않고 브라우저 기본 네트워크 요청으로 보낸다.
});
