//
// Scripts
//

console.log('%cIf you\'re looking at this text, I think you\'re pretty cool!', 'color: #42f578');

function redirectOnFailure(responseText) {
  var reason = responseText.replace(/^failure!\s*/, '').split('\n').join(' ');
  if (/session is invalid/i.test(reason)) {
    window.location.href = '/connect';
    return;
  }
  window.location.href = '/error?reason=' + encodeURIComponent(reason);
}

function deleteLogin() {
    fetch('/logout', { method: 'POST', credentials: 'same-origin' }).finally(function () {
        location.reload();
    });
}

var sidebarToggle = document.getElementById('sidebarToggle');
if (sidebarToggle) {
  sidebarToggle.addEventListener('click', function (event) {
    event.preventDefault();
    document.body.classList.toggle('sb-sidenav-toggled');
  });
}

var layoutContent = document.getElementById('layoutSidenav_content');
if (layoutContent) {
  layoutContent.addEventListener('click', function () {
    if (window.innerWidth < 992 && document.body.classList.contains('sb-sidenav-toggled')) {
      document.body.classList.remove('sb-sidenav-toggled');
    }
  });
}

window.addEventListener('resize', function () {
  if (window.innerWidth >= 992) {
    document.body.classList.remove('sb-sidenav-toggled');
  }
});
