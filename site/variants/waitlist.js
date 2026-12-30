// Set this to the release owner's confirmed Buttondown embed URL for all three pages.
const waitlistEndpoint = '';
const form = document.querySelector('.join');
const statusNote = document.getElementById('signup-note');
if (waitlistEndpoint) {
  form.action = waitlistEndpoint;
  statusNote.textContent = 'Release notification via Buttondown.';
} else {
  form.addEventListener('submit', event => {
    event.preventDefault();
    statusNote.textContent = 'Preview only. Your email stayed in this browser.';
  });
}
form.querySelector('button').disabled = false;
