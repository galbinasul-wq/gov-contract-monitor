/**
 * Gov Contract Monitor -- same-day DoD contracts.
 *
 * Runs inside the Gmail account that is subscribed to war.gov's
 * "Contract Announcements" emails. Every 10 minutes it looks for a new
 * "Contracts For ..." email, keeps only the contract text (no links, no
 * email addresses), and starts the "DoD Contracts Email (same day)" workflow
 * on GitHub with that text. Then it labels the email so it is sent only once.
 *
 * Setup (once): Project Settings -> Script properties -> add
 *   GITHUB_TOKEN = fine-grained token, repo gov-contract-monitor, "Actions: Read and write"
 * then run setup() once and allow the permissions it asks for.
 */
const REPO = 'galbinasul-wq/gov-contract-monitor';
const WORKFLOW = 'dod_email.yml';
const LABEL = 'gcm-sent';

function setup() {
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('forwardContractsEmails').timeBased().everyMinutes(10).create();
  GmailApp.getUserLabelByName(LABEL) || GmailApp.createLabel(LABEL);
  forwardContractsEmails();
}

function forwardContractsEmails() {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Script property GITHUB_TOKEN is missing');
  const label = GmailApp.getUserLabelByName(LABEL) || GmailApp.createLabel(LABEL);
  const threads = GmailApp.search('subject:"Contracts For" newer_than:3d -label:' + LABEL, 0, 10);
  threads.forEach(thread => {
    const msg = thread.getMessages().pop();
    const html = msg.getBody();
    const link = (html.match(/https?:\/\/(?:www\.)?(?:war|defense)\.gov\/News\/Contracts\/Contract(?:-View)?\/Article\/\d+\/[^"'\s&<>?]*/i) || [''])[0];
    const text = toText(html);
    const gz = Utilities.gzip(Utilities.newBlob(text, 'text/plain', 'c.txt'));
    const payload = {
      ref: 'main',
      inputs: {
        subject: msg.getSubject().slice(0, 200),
        article_url: link,
        email_date: Utilities.formatDate(msg.getDate(), 'GMT', "EEE, dd MMM yyyy HH:mm:ss 'GMT'"),
        body_gz_b64: Utilities.base64Encode(gz.getBytes()),
      },
    };
    const res = UrlFetchApp.fetch('https://api.github.com/repos/' + REPO + '/actions/workflows/' + WORKFLOW + '/dispatches', {
      method: 'post', contentType: 'application/json', muteHttpExceptions: true,
      headers: { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json' },
      payload: JSON.stringify(payload),
    });
    if (res.getResponseCode() === 204) {
      thread.addLabel(label);
    } else {
      console.error('GitHub said ' + res.getResponseCode() + ': ' + res.getContentText().slice(0, 300));
    }
  });
}

/** HTML email -> plain text, one paragraph per line, without links or addresses. */
function toText(html) {
  let t = html.replace(/<(script|style)[\s\S]*?<\/\1>/gi, '')
              .replace(/<br\s*\/?>/gi, '\n')
              .replace(/<(p|div|tr|li|h\d|table)[\s>]/gi, m => '\n' + m)
              .replace(/<\/(p|div|tr|li|h\d|table)>/gi, '\n')
              .replace(/<[^>]+>/g, '')
              .replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&').replace(/&#36;|&dollar;/g, '$')
              .replace(/&quot;/g, '"').replace(/&#39;|&rsquo;|&lsquo;/g, "'")
              .replace(/&ldquo;|&rdquo;/g, '"').replace(/&mdash;|&ndash;/g, '-')
              .replace(/&#(\d+);/g, (m, d) => String.fromCharCode(+d));
  t = t.replace(/https?:\/\/\S+/g, '').replace(/[\w.+-]+@[\w-]+\.[\w.-]+/g, '');
  const end = t.search(/You are subscribed|Manage Subscriptions|Unsubscribe|This email was sent/i);
  if (end > 0) t = t.slice(0, end);
  return t.split('\n').map(l => l.replace(/[ \t]+/g, ' ').trim()).filter(Boolean).join('\n');
}
