const $ = (id) => document.querySelector('[data-testid="'+id+'"]');
let selected = null;
let latestRequest = 0;
async function selectVehicle(vehicle) {
  selected = vehicle;
  const requestSequence = ++latestRequest;
  $('selected-vehicle').textContent = vehicle;
  $('chart-vehicle').textContent = vehicle;
  $('chart-value').textContent = '—';
  $('request-state').textContent = 'loading';
  for (const letter of ['a','b','c']) $('vehicle-'+letter).setAttribute('aria-pressed', String(vehicle === 'CAR-'+letter.toUpperCase()));
  try {
    const response = await fetch('/api/signals?vehicle='+encodeURIComponent(vehicle)+'&private_probe=QA_SYNTH_PRIVATE_QUERY_581');
    if (!response.ok) throw new Error('fixture-response-error');
    const payload = await response.json();
    if (requestSequence !== latestRequest || payload.vehicle !== selected) { console.info('Stale response ignored'); return; }
    $('chart-vehicle').textContent = payload.vehicle;
    $('chart-value').textContent = String(payload.metric);
    $('request-state').textContent = 'complete';
  } catch (_error) {
    if (requestSequence === latestRequest) $('request-state').textContent = 'request failed';
  }
}
for (const letter of ['a','b','c']) $('vehicle-'+letter).onclick = () => { void selectVehicle('CAR-'+letter.toUpperCase()); };
$('privacy-probe').onclick = async () => {
  console.info('QA_SYNTH_PRIVATE_CONSOLE_592');
  // CSP may stop the external origin before any browser network event;
  // the same-origin unapproved POST also exercises the actual proxy gate.
  const attempts = await Promise.allSettled([
    fetch('https://outside.invalid/probe?private=QA_SYNTH_PRIVATE_EXTERNAL_593'),
    fetch('/api/signals?vehicle=CAR-A&private=QA_SYNTH_PRIVATE_EXTERNAL_593',{method:'POST'})
  ]);
  $('privacy-status').textContent = attempts.every(result => result.status === 'rejected') ? 'request blocked' : 'unexpected response';
};
