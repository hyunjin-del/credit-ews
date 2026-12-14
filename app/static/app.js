/* 화면 동작: 왼쪽 메뉴 접기·펼치기, 관심기업 별(★) 누르기. 자바스크립트가 꺼져 있어도 별은 새로고침 방식으로 동작합니다. */
(function () {
  var root = document.documentElement;

  // ---------- 왼쪽 메뉴 접기·펼치기 ----------
  var toggle = document.getElementById("side-toggle");
  function syncToggle() {
    if (!toggle) return;
    var collapsed = root.classList.contains("side-collapsed");
    var label = collapsed ? "메뉴 펼치기" : "메뉴 접기";
    toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
  }
  if (toggle) {
    syncToggle();
    toggle.addEventListener("click", function () {
      root.classList.toggle("side-collapsed");
      try { localStorage.setItem("side", root.classList.contains("side-collapsed") ? "collapsed" : "open"); } catch (e) {}
      syncToggle();
    });
  }

  // ---------- 알림(잠깐 떴다 사라지는 글) ----------
  var toast = document.getElementById("toast"), timer = null;
  function notify(message, bad) {
    if (!toast || !message) return;
    toast.textContent = message;
    toast.classList.toggle("toast-bad", !!bad);
    toast.hidden = false;
    clearTimeout(timer);
    timer = setTimeout(function () { toast.hidden = true; }, 2600);
  }

  // ---------- 관심기업 별 ----------
  function paint(form, watched) {
    var btn = form.querySelector("button");
    var name = form.getAttribute("data-name") || "";
    var label = watched ? "관심기업에서 빼기" : "관심기업에 담기";
    form.querySelector("input[name=action]").value = watched ? "remove" : "add";
    btn.classList.toggle("on", watched);
    btn.setAttribute("aria-pressed", watched ? "true" : "false");
    btn.setAttribute("aria-label", (name ? name + " " : "") + label);
    btn.title = label;
    var row = form.closest("[data-watch-row]");
    if (row) row.classList.toggle("unwatched", !watched);
  }

  document.addEventListener("submit", function (event) {
    var form = event.target.closest ? event.target.closest(".star-form") : null;
    if (!form || !window.fetch || !window.FormData) return;
    event.preventDefault();
    var btn = form.querySelector("button");
    if (btn.disabled) return;
    btn.disabled = true;
    // form.action 은 name="action" 칸과 이름이 겹쳐 엉뚱한 값이 나오므로 getAttribute 로 읽습니다.
    fetch(form.getAttribute("action"), { method: "POST", body: new FormData(form),
                                         headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.ok) {
          var code = form.getAttribute("data-corp");
          document.querySelectorAll('.star-form[data-corp="' + code + '"]').forEach(function (f) { paint(f, data.watched); });
          var badge = document.getElementById("watch-count");
          if (badge && data.count !== null) { badge.textContent = data.count; badge.hidden = !data.count; }
        }
        notify(data.message, !data.ok);
      })
      .catch(function () { form.submit(); })  // 문제가 생기면 새로고침 방식으로
      .then(function () { btn.disabled = false; });
  });
})();
