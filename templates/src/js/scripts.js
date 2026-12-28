//
// Scripts
//

console.log('%cIf you\'re looking at this text, I think you\'re pretty cool!', 'color: #42f578');

// Friend code validation, mirroring api/love.py.
//
// A friend code is the decimal representation of a checksum byte followed by
// the 8-digit hex principal ID. The checksum byte is the first byte of the
// SHA-1 hash of the principal ID (encoded as a little-endian 32-bit integer),
// shifted right by one bit.
async function isValidFriendCode(value) {
  const digits = String(value).replace(/\D/g, '');
  if (!digits || digits.length > 12) {
    return false;
  }

  if (!crypto.subtle) {
    // Web Crypto is unavailable outside secure contexts; let the server check it.
    return true;
  }

  const friendCodeHex = Number(digits.padStart(12, '0'))
    .toString(16)
    .toUpperCase()
    .padStart(10, '0');
  const checksumByte = parseInt(friendCodeHex.slice(0, 2), 16);
  const principalId = parseInt(friendCodeHex.slice(2), 16);

  const principalIdBytes = new Uint8Array([
    principalId & 0xff,
    (principalId >>> 8) & 0xff,
    (principalId >>> 16) & 0xff,
    (principalId >>> 24) & 0xff,
  ]);
  const digest = await crypto.subtle.digest('SHA-1', principalIdBytes);
  const expectedChecksum = new Uint8Array(digest)[0] >> 1;

  return expectedChecksum === checksumByte;
}

const registerForm = document.getElementById('registerForm');
if (registerForm) {
  const friendCodeInput = document.getElementById('inputFC');
  const registerSubmit = document.getElementById('registerSubmit');
  let validationId = 0;

  async function updateSubmitState() {
    const currentId = ++validationId;
    const valid = await isValidFriendCode(friendCodeInput.value);
    // Ignore stale results if the user typed again while the hash was running.
    if (currentId !== validationId) {
      return;
    }
    registerSubmit.disabled = !valid;
  }

  friendCodeInput.addEventListener('input', function () {
    friendCodeInput.setCustomValidity('');
    registerSubmit.disabled = true;
    updateSubmitState();
  });

  registerForm.addEventListener('submit', async function (event) {
    event.preventDefault();
    const valid = await isValidFriendCode(friendCodeInput.value);
    if (!valid) {
      registerSubmit.disabled = true;
      friendCodeInput.setCustomValidity(
        'That is not a valid friend code. Please check the digits and try again.'
      );
      friendCodeInput.reportValidity();
      return;
    }
    friendCodeInput.setCustomValidity('');
    registerForm.submit();
  });

  updateSubmitState();
}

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
