/**
 * Famus / Alcohol Armor / Wook Water and Pivot Energy Drink
 * → Spark Event Confirmation / Cancel
 *
 * Bind this file on either workbook. The active spreadsheet id is what the
 * API uses. Column H (Brand) matters only on the Famus group sheet. The
 * Pivot sheet has no Brand column; every row is Pivot Energy Drink.
 *
 *   Famus group:
 *     https://docs.google.com/spreadsheets/d/1xnnzFb3s0mAV-6abyzmPzEX3wjtObD8Bv4qQsr8VB6A
 *   Pivot Energy:
 *     https://docs.google.com/spreadsheets/d/1kMuUWZtaEJ0rbvsDzE-uI3FkBTIJdX_LbnEqYaAHG4I
 *
 * Same Apps Script pattern as the Torch retail schedule. The Torch
 * confirmation email includes that row's standing check-in link, BA
 * materials, and catalog SKUs. On the Famus sheet a brand not named in H
 * is left out.
 *
 * Setup (one-time, Kyle or an Ignite sheet editor):
 *   1. Extensions → Apps Script → paste this file.
 *   2. Project Settings → Script properties:
 *        SPARK_API_BASE    = https://spark-api-new-490085168610.us-central1.run.app
 *          (optional; defaults to the prod Cloud Run URL above)
 *      Run `createSheetKey` once and add the fingerprint it logs to
 *      events/sheet_keys.py. The key itself is never copied anywhere.
 *   3. Share the sheet with spark-api-new-sa@spark-479222.iam.gserviceaccount.com
 *      as Editor (status write-back).
 *   4. Run `installTriggers` once (authorize as the installing Google user).
 *   5. Run `ensureConfirmationColumns` once. It finds columns by header
 *      name and only appends a header that is missing (Resend Confirmation).
 *      Checkbox validation is Send / Cancel / Force Resend /
 *      Resend Confirmation only.
 *
 * Famus live tab (gid 0, "Schedule"; was "Sheet1"), read 2026-10-21.
 * Do not hardcode letters in onEdit; _postRow_ resolves them with
 * _colIndex_, keeping the FIRST header when Confirmation Status is
 * duplicated at AA–AD.
 *
 * Pivot live tab (gid 0, "Retail Schedule"), read 2026-10-22. The grid
 * is 41 columns (A–AO). There is no Brand column and no
 * "Event Confirmation Sent?" column — P is BA Name. Do not hardcode AX.
 * Headers already on the grid: Send V, Cancel W, Force X, Status Y,
 * Sent At Z, Error AA, UUID AB, Resend AC. onEdit resolves them by name.
 *
 * Usage matches Torch:
 *   - Check **Send Confirmation** → staffing@ confirmation email (Retail Sampling).
 *   - Check **Cancel Confirmation** → cancel email if previously Sent.
 *   - Unchecking Send does nothing.
 *   - BA didn't get mail: check **Resend Confirmation** (one-shot).
 *   - Menu Spark Confirmations → Send confirmations for tomorrow (bulk).
 */

var FAMUS_GROUP_SHEET_ID = '1xnnzFb3s0mAV-6abyzmPzEX3wjtObD8Bv4qQsr8VB6A';
var PIVOT_SHEET_ID = '1kMuUWZtaEJ0rbvsDzE-uI3FkBTIJdX_LbnEqYaAHG4I';
var ALLOWED_SHEET_IDS = {};
ALLOWED_SHEET_IDS[FAMUS_GROUP_SHEET_ID] = true;
ALLOWED_SHEET_IDS[PIVOT_SHEET_ID] = true;
var DEFAULT_API_BASE =
  'https://spark-api-new-490085168610.us-central1.run.app';
var ENDPOINT_PATH = '/internal/brand-group-sheet-event-confirmation';

var HEADER_SEND = 'Send Confirmation';
var HEADER_CANCEL = 'Cancel Confirmation';
var HEADER_FORCE = 'Force Resend';
var HEADER_RESEND = 'Resend Confirmation';
var HEADER_STATUS = 'Confirmation Status';
var HEADER_SENT_AT = 'Confirmation Sent At';
var HEADER_ERROR = 'Confirmation Error';
var HEADER_UUID = 'Spark Confirmation UUID';

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Spark Confirmations')
    .addItem('Send confirmations for tomorrow', 'sendConfirmationsForTomorrow')
    .addItem('Ensure confirmation columns', 'ensureConfirmationColumns')
    .addItem('Install onEdit trigger', 'installTriggers')
    .addToUi();
}

function installTriggers() {
  var ss = SpreadsheetApp.getActive();
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'onConfirmationEdit') {
      ScriptApp.deleteTrigger(t);
    }
  });
  ScriptApp.newTrigger('onConfirmationEdit')
    .forSpreadsheet(ss)
    .onEdit()
    .create();
  SpreadsheetApp.getUi().alert('Installable onEdit trigger ready.');
}

function ensureConfirmationColumns() {
  var sheet = _retailScheduleSheet_();
  var headers = _headerRow_(sheet);
  var needed = [
    HEADER_SEND,
    HEADER_CANCEL,
    HEADER_FORCE,
    HEADER_STATUS,
    HEADER_SENT_AT,
    HEADER_ERROR,
    HEADER_UUID,
    HEADER_RESEND,
  ];
  var missing = [];
  needed.forEach(function (name) {
    if (_colIndex_(headers, name) < 0) missing.push(name);
  });
  if (missing.length) {
    // getRange's 4th arg is column count, not an end column. Append only
    // after the last real header (trailing blanks trimmed in _headerRow_).
    // Refuse if those cells already have a header — never clobber Y/AB
    // or any other existing column. Existing Send/Cancel/Status columns
    // are found by name above, wherever they sit.
    var startCol = headers.length + 1;
    var occupied = sheet.getRange(1, startCol, 1, missing.length).getValues()[0];
    var blocked = false;
    for (var i = 0; i < occupied.length; i++) {
      if (String(occupied[i] || '').trim()) {
        blocked = true;
        break;
      }
    }
    if (blocked) {
      SpreadsheetApp.getActive().toast(
        'Not appending — cells after the last header are already used. ' +
          'Confirmation columns are resolved by header name.'
      );
    } else {
      sheet.getRange(1, startCol, 1, missing.length).setValues([missing]);
      headers = headers.concat(missing);
    }
  }
  [HEADER_SEND, HEADER_CANCEL, HEADER_FORCE, HEADER_RESEND].forEach(function (name) {
    var col = _colIndex_(headers, name) + 1;
    if (col < 1) return;
    var range = sheet.getRange(2, col, Math.max(sheet.getMaxRows() - 1, 1), 1);
    var rule = SpreadsheetApp.newDataValidation()
      .requireCheckbox()
      .setAllowInvalid(false)
      .build();
    range.setDataValidation(rule);
  });
  SpreadsheetApp.getActive().toast('Confirmation columns ready.');
}

/**
 * Installable onEdit — fires for Send / Cancel / Resend checkbox TRUE.
 * Unchecking Send is intentionally a no-op.
 * Resend Confirmation clears itself before the request returns so it
 * cannot stay checked and double-fire on the next edit.
 */
function onConfirmationEdit(e) {
  if (!e || !e.range) return;
  var sheet = e.range.getSheet();
  if (!ALLOWED_SHEET_IDS[sheet.getParent().getId()]) return;
  if (e.range.getRow() < 2 || e.range.getNumRows() !== 1 || e.range.getNumColumns() !== 1) {
    return;
  }
  var headers = _headerRow_(sheet);
  var col = e.range.getColumn() - 1;
  var header = (headers[col] || '').toString().trim();
  var value = e.value;
  var checked =
    value === true ||
    value === 'TRUE' ||
    value === 'true' ||
    value === 'TRUE' ||
    String(value).toUpperCase() === 'TRUE';
  if (!checked) return;

  var row = e.range.getRow();
  if (header === HEADER_RESEND) {
    // Clear before the slow POST so a crash or a later Send edit cannot
    // see a sticky TRUE. Script writes do not re-enter onEdit.
    e.range.setValue(false);
    _postRow_(sheet, row, 'send', false, true);
    return;
  }

  var action = null;
  if (header === HEADER_SEND) action = 'send';
  if (header === HEADER_CANCEL) action = 'cancel';
  if (!action) return;

  _postRow_(sheet, row, action, false, false);
}

function sendConfirmationsForTomorrow() {
  var sheet = _retailScheduleSheet_();
  var headers = _headerRow_(sheet);
  var dateCol = _colIndex_(headers, 'Date');
  var statusCol = _colIndex_(headers, HEADER_STATUS);
  var sendCol = _colIndex_(headers, HEADER_SEND);
  if (dateCol < 0 || sendCol < 0) {
    SpreadsheetApp.getUi().alert('Missing Date or Send Confirmation column.');
    return;
  }
  var tomorrow = new Date();
  tomorrow.setHours(0, 0, 0, 0);
  tomorrow.setDate(tomorrow.getDate() + 1);
  var last = sheet.getLastRow();
  var queued = 0;
  for (var r = 2; r <= last; r++) {
    var dateVal = sheet.getRange(r, dateCol + 1).getValue();
    if (!_isSameCalendarDay_(dateVal, tomorrow)) continue;
    var status = statusCol >= 0
      ? String(sheet.getRange(r, statusCol + 1).getValue() || '')
      : '';
    if (/^sent/i.test(status.trim())) continue;
    if (/^cancelled/i.test(status.trim())) continue;
    sheet.getRange(r, sendCol + 1).setValue(true);
    _postRow_(sheet, r, 'send', false, false);
    queued++;
  }
  SpreadsheetApp.getUi().alert('Queued ' + queued + ' tomorrow row(s).');
}

function _postedCell_(key, cell) {
  if (Object.prototype.toString.call(cell) !== '[object Date]') {
    return cell;
  }
  var tz = Session.getScriptTimeZone();
  var name = String(key || '').trim().toLowerCase();
  // Time-only cells sit on the Sheets epoch (1899-12-30). A date format
  // drops the clock and the API rejects "Dec 30, 1899".
  if (name === 'start time' || name === 'end time' || cell.getFullYear() < 1905) {
    return Utilities.formatDate(cell, tz, 'h:mm a');
  }
  return Utilities.formatDate(cell, tz, 'MMM d, yyyy');
}

function _postRow_(sheet, rowNumber, action, dryRun, resend) {
  var props = PropertiesService.getScriptProperties();
  var secret =
    props.getProperty('SPARK_SHEET_KEY') || props.getProperty('SPARK_CRON_SECRET');
  if (!secret) {
    SpreadsheetApp.getActive().toast('This sheet has no Spark key. Run createSheetKey in Apps Script.');
    return;
  }
  var base = props.getProperty('SPARK_API_BASE') || DEFAULT_API_BASE;
  var headers = _headerRow_(sheet);
  var rowValues = sheet
    .getRange(rowNumber, 1, 1, headers.length)
    .getValues()[0];
  var values = {};
  for (var i = 0; i < headers.length; i++) {
    var key = (headers[i] || '').toString().trim();
    if (!key) continue;
    // Columns W–Z and AA–AD share header names. Keep the first (W–Z).
    if (Object.prototype.hasOwnProperty.call(values, key)) continue;
    values[key] = _postedCell_(key, rowValues[i]);
  }

  var payload = {
    action: action,
    rowNumber: rowNumber,
    sheetId: sheet.getParent().getId(),
    dryRun: !!dryRun,
    // One-shot flag. Not the Force Resend column, and not the checkbox
    // cell (that is cleared before this POST).
    resend: !!resend,
    values: values,
  };

  var resp = _postToSpark_(base.replace(/\/$/, '') + ENDPOINT_PATH, {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify(payload),
    muteHttpExceptions: true,
  });
  var code = resp.getResponseCode();
  var body = resp.getContentText();
  Logger.log('row %s action=%s resend=%s → %s %s', rowNumber, action, !!resend, code, body);
  var parsed = null;
  try {
    parsed = JSON.parse(body);
  } catch (err) {
    parsed = null;
  }
  var apiMessage =
    parsed && parsed.message ? String(parsed.message) : '';
  if (code >= 400 || (parsed && parsed.ok === false)) {
    var toast =
      apiMessage ||
      'Spark ' + action + ' failed (HTTP ' + code + ') — see Apps Script logs';
    if (resend) toast = 'Resend failed — ' + toast;
    // Keep toast readable; full body is in Logger.
    if (toast.length > 160) toast = toast.substring(0, 157) + '…';
    SpreadsheetApp.getActive().toast(toast);
    return;
  }
  if (resend) {
    var who = values['Email'] || values['BA Name'] || 'the BA';
    SpreadsheetApp.getActive().toast('Resent to ' + who);
    return;
  }
  if (
    parsed &&
    (parsed.alreadySent === true ||
      (parsed.details && parsed.details.already_sent === true))
  ) {
    SpreadsheetApp.getActive().toast(
      apiMessage || 'Already sent — stamped Sent (no new email)'
    );
  }
}

function _retailScheduleSheet_() {
  var ss = SpreadsheetApp.getActive();
  if (!ss || !ALLOWED_SHEET_IDS[ss.getId()]) {
    throw new Error(
      'This script only runs on the Famus group sheet or the Pivot Energy sheet.'
    );
  }
  var sheets = ss.getSheets();
  for (var i = 0; i < sheets.length; i++) {
    if (sheets[i].getName() === 'Retail Schedule') return sheets[i];
  }
  return sheets[0];
}

function _headerRow_(sheet) {
  var width = Math.max(sheet.getLastColumn(), 40);
  var headers = sheet
    .getRange(1, 1, 1, width)
    .getValues()[0]
    .map(function (h) {
      return (h || '').toString();
    });
  while (headers.length && !String(headers[headers.length - 1] || '').trim()) {
    headers.pop();
  }
  return headers;
}

function _colIndex_(headers, name) {
  var target = String(name || '')
    .trim()
    .toLowerCase();
  for (var i = 0; i < headers.length; i++) {
    if (String(headers[i] || '').trim().toLowerCase() === target) return i;
  }
  return -1;
}

function _isSameCalendarDay_(value, day) {
  if (!value) return false;
  var d = value;
  if (Object.prototype.toString.call(value) !== '[object Date]') {
    d = new Date(value);
  }
  if (isNaN(d.getTime())) return false;
  return (
    d.getFullYear() === day.getFullYear() &&
    d.getMonth() === day.getMonth() &&
    d.getDate() === day.getDate()
  );
}

// ---------------------------------------------------------------------------
// This sheet's own Spark key. It is made here, stays in this script's
// properties, and is never logged or shown. Only its fingerprint is logged,
// and that is safe to share. Order: createSheetKey, send Ignite the
// fingerprint, wait for the server release, testSheetKey, removeOldKey.
// ---------------------------------------------------------------------------

/** Run once. Logs the key's fingerprint; running it again changes nothing. */
function createSheetKey() {
  var props = PropertiesService.getScriptProperties();
  var key = props.getProperty('SPARK_SHEET_KEY');
  if (!key) {
    var random = '';
    for (var i = 0; i < 4; i++) random += Utilities.getUuid();
    key = _sha256Hex_(random);
    props.setProperty('SPARK_SHEET_KEY', key);
  }
  Logger.log(_sha256Hex_(key));
}

/** Asks Spark whether it accepts this sheet's key. Sends no email. */
function testSheetKey() {
  if (!_sendUsesSheetKey_()) {
    Logger.log(
      'Send in this script does not use the sheet key yet. _postRow_ must ' +
        'read SPARK_SHEET_KEY and send with _postToSpark_.'
    );
    return false;
  }
  var props = PropertiesService.getScriptProperties();
  var key = props.getProperty('SPARK_SHEET_KEY');
  if (!key) {
    Logger.log('This sheet has no key yet. Run createSheetKey first.');
    return false;
  }
  var base = props.getProperty('SPARK_API_BASE') || DEFAULT_API_BASE;
  var reply = UrlFetchApp.fetch(base.replace(/\/$/, '') + ENDPOINT_PATH, {
    method: 'post',
    contentType: 'application/json',
    headers: { 'X-Sheet-Key': key },
    payload: JSON.stringify({
      action: 'cancel',
      rowNumber: 2,
      sheetId: SpreadsheetApp.getActive().getId(),
      dryRun: true,
      values: {},
    }),
    muteHttpExceptions: true,
  });
  var answer = null;
  try {
    answer = JSON.parse(reply.getContentText());
  } catch (err) {
    answer = null;
  }
  var accepted =
    reply.getResponseCode() === 200 &&
    !!answer &&
    answer.ok === true &&
    answer.dryRun === true;
  Logger.log(
    accepted
      ? 'Spark accepts this sheet key.'
      : 'Spark did not accept this sheet key (HTTP ' + reply.getResponseCode() + ').'
  );
  return accepted;
}

/**
 * Deletes the old shared key, only once Send uses this sheet's own key and
 * Spark accepts it.
 */
function removeOldKey() {
  if (!testSheetKey()) {
    Logger.log('Nothing was removed.');
    return;
  }
  PropertiesService.getScriptProperties().deleteProperty('SPARK_CRON_SECRET');
  Logger.log('Old key removed. This sheet now uses only its own key.');
}

/** Reads the Send code itself: testSheetKey asks Spark without going through it. */
function _sendUsesSheetKey_() {
  var send = typeof _postRow_ === 'function' ? _postRow_.toString() : '';
  return (
    send.indexOf('SPARK_SHEET_KEY') >= 0 && send.indexOf('_postToSpark_(') >= 0
  );
}

/**
 * Sends with this sheet's key. Falls back to the old key once, and only on a
 * 401: Spark answers that before it reads the request, so nothing was sent.
 */
function _postToSpark_(url, options) {
  var props = PropertiesService.getScriptProperties();
  var sheetKey = props.getProperty('SPARK_SHEET_KEY');
  var oldKey = props.getProperty('SPARK_CRON_SECRET');
  if (sheetKey) {
    options.headers = { 'X-Sheet-Key': sheetKey };
    var resp = UrlFetchApp.fetch(url, options);
    if (resp.getResponseCode() !== 401 || !oldKey) return resp;
  }
  options.headers = { 'X-Cron-Secret': oldKey };
  return UrlFetchApp.fetch(url, options);
}

function _sha256Hex_(text) {
  return Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256,
    text,
    Utilities.Charset.UTF_8
  )
    .map(function (b) {
      return ('0' + (b & 0xff).toString(16)).slice(-2);
    })
    .join('');
}
