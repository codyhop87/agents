// A timer for the paper runs that doesn't need your Mac. GitHub's own timer drops
// most of its starts, so this Google Apps Script, in your own Google account, asks
// GitHub to start the "Paper run" workflow once an hour from 8 AM to midnight
// (New York time). due.sh on GitHub still decides, so each 2-hour window runs once.
//
// Setup (once): see "Running with your Mac off" in README.md.
//   1. Paste this file into a new project at script.google.com.
//   2. Project Settings > Script properties: add GITHUB_TOKEN = a fine-grained token
//      for the paper-agent repo only, with "Actions: Read and write".
//   3. Run setup() once and allow it. That creates the hourly trigger.
// Check it: Executions (left sidebar) lists each try and what GitHub answered.

var REPO = 'codyhop87/paper-agent';
var WORKFLOW = 'paper-run.yml';

function tick() {
  var hour = Number(Utilities.formatDate(new Date(), 'America/New_York', 'H'));
  if (hour < 8) return;                       // runs are 8 AM to midnight
  var token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Add GITHUB_TOKEN under Project Settings > Script properties.');
  var url = 'https://api.github.com/repos/' + REPO + '/actions/workflows/' + WORKFLOW + '/dispatches';
  var options = {
    method: 'post',
    contentType: 'application/json',
    headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json'},
    payload: JSON.stringify({ref: 'main', inputs: {timer: 'yes'}}),
    muteHttpExceptions: true
  };
  for (var attempt = 1; attempt <= 3; attempt++) {
    var res = UrlFetchApp.fetch(url, options);
    if (res.getResponseCode() === 204) { console.log('Asked GitHub for a run.'); return; }
    console.warn('GitHub answered ' + res.getResponseCode() + ': ' + res.getContentText());
    if (res.getResponseCode() < 500) break;   // a bad token won't fix itself
    Utilities.sleep(20000);
  }
  throw new Error('GitHub did not start a run.');  // shows as Failed in Executions
}

function setup() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger('tick').timeBased().everyHours(1).create();
  tick();                                     // try once now, so you see it work
}
