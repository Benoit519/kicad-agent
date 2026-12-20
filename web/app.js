'use strict';

const STATUS_LABELS = {
  running: 'En cours',
  awaiting_validation: 'À valider',
  finished: 'Terminé',
  failed: 'Échec',
  stalled: 'Interrompu',
};

const OUTCOME_LABELS = {
  applied: 'Appliqué',
  undone: 'Modification annulée, fichier restauré',
  declined: 'Refusé par vous',
  refused: 'Refusé par l\u2019agent',
  rolled_back: 'Annulé, fichier d\u2019origine restauré',
  nothing_to_fix: 'Rien à corriger',
  needs_clarification: 'Précision nécessaire',
  plan_failed: 'Plan impossible',
  image_analyzed: 'Photo analysée, rien n\u2019a été modifié',
};

const POLL_MS = 2000;
const SCHEMATIC_KEY = 'kicadAgentSchematic';
const PHOTO_KEY = 'kicadAgentPhoto';
const PARTS_KEY = 'kicadAgentParts';
const MAX_PART_FILE_BYTES = 20 * 1024 * 1024;
const PART_KINDS = { footprint: 'Empreinte', model: 'Modèle 3D', symbol: 'Symbole' };
const MAX_PHOTO_BYTES = 5 * 1024 * 1024;
const PHOTO_TYPES = ['image/png', 'image/jpeg', 'image/webp'];
const PHOTO_ANALYZE_TEXT = 'Analyse de la photo';
const PHOTO_REPRODUCE_TEXT = 'Reproduction du circuit de la photo dans ce schéma';
const PCB_SYNC_REQUEST = 'Update the PCB from the schematic.';

function requestTitle(request) {
  if (request === PCB_SYNC_REQUEST) return 'Mise à jour du PCB depuis le schéma';
  return request || 'Corrections ERC automatiques';
}

function isPcb(path) {
  return String(path).trim().toLowerCase().endsWith('.kicad_pcb');
}

const state = { selected: null, rendered: '', busy: false, photo: null, parts: [] };

const $ = (id) => document.getElementById(id);

// Every value shown comes from the API (model output, schematic text): only textContent is used, never HTML.
function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  if (options.text !== undefined) node.textContent = options.text;
  if (options.className) node.className = options.className;
  for (const [name, value] of Object.entries(options.attrs || {})) node.setAttribute(name, value);
  for (const child of children) if (child) node.append(child);
  return node;
}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function describeDetail(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg || JSON.stringify(item)).join(' ; ');
  return 'Erreur inattendue';
}

async function api(path, method = 'GET', body = undefined) {
  const headers = {};
  const options = { method, headers };
  if (body !== undefined) {
    if (body instanceof Blob) {
      headers['Content-Type'] = body.type;
      options.body = body;
    } else {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (error) {
    throw new ApiError(0, 'Serveur injoignable');
  }
  let data = null;
  try {
    data = await response.json();
  } catch (error) {
    data = null;
  }
  if (!response.ok) {
    const message = describeDetail(data && data.detail);
    throw new ApiError(response.status, message);
  }
  return data;
}

function setMessage(node, text, ok = false) {
  node.textContent = text;
  node.classList.toggle('ok', ok);
}

function baseName(path) {
  return String(path).split(/[\\/]/).pop();
}

function formatTime(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('fr-FR');
}

function badge(label, className) {
  return el('span', { text: label, className: `badge ${className}` });
}

function renderList(runs) {
  const list = $('run-list');
  list.replaceChildren();
  if (!runs.length) {
    list.append(el('li', { text: 'Aucune demande pour le moment.', className: 'hint' }));
    return;
  }
  for (const run of runs) {
    const button = el('button', { className: 'run-item', attrs: { type: 'button', 'data-id': run.run_id } },
      el('span', { text: `${run.image_id ? '[photo] ' : ''}${requestTitle(run.request).slice(0, 80)}`, className: 'title' }),
      el('span', { text: `${baseName(run.schematic)} · ${formatTime(run.created_at)}`, className: 'meta' }),
      badge(STATUS_LABELS[run.status] || run.status, run.status));
    if (run.run_id === state.selected) button.setAttribute('aria-current', 'true');
    button.addEventListener('click', () => select(run.run_id));
    list.append(el('li', {}, button));
  }
}

function ercTable(before, after, label = 'Violation ERC') {
  const types = [...new Set([...Object.keys(before || {}), ...Object.keys(after || {})])].sort();
  if (!types.length) return el('p', { text: 'Aucune violation avant ni après.', className: 'hint' });
  const table = el('table', {},
    el('thead', {}, el('tr', {}, el('th', { text: label }),
      el('th', { text: 'Avant', className: 'num' }), el('th', { text: 'Après', className: 'num' }))));
  const body = el('tbody');
  for (const type of types) {
    const was = (before || {})[type] || 0;
    const now = (after || {})[type] || 0;
    body.append(el('tr', {}, el('td', { text: type }), el('td', { text: String(was), className: 'num' }),
      el('td', { text: String(now), className: `num ${now > was ? 'worse' : now < was ? 'better' : ''}` })));
  }
  table.append(body);
  return table;
}

function changeList(changes) {
  const list = el('ol', { className: 'changes' });
  for (const change of changes || []) list.append(el('li', { text: change }));
  return list;
}

const PREVIEW_NAME = /^[0-9a-f]{16}-(before|after)-[1-4]\.svg$/;

function previewFigure(name, caption, light) {
  if (!name || !PREVIEW_NAME.test(name)) return el('figure', { className: 'preview-figure' },
    el('p', { text: 'Nouvelle page', className: 'hint' }), el('figcaption', { text: caption }));
  const url = `/previews/${encodeURIComponent(name)}`;
  const image = el('img', { className: light ? 'preview light' : 'preview', attrs: { src: url, alt: caption } });
  // KiCad draws an empty board as an SVG without size.
  image.addEventListener('load', () => { if (!image.naturalWidth) image.replaceWith(el('p', { text: 'Vide', className: 'hint' })); });
  const link = el('a', { attrs: { href: url, target: '_blank', rel: 'noopener', title: 'Ouvrir en grand' } }, image);
  return el('figure', { className: 'preview-figure' }, link, el('figcaption', { text: caption }));
}

function previewBlock(preview, title, light = false) {
  const pages = preview && Array.isArray(preview.pages) ? preview.pages : [];
  if (!pages.length) return null;
  const block = el('div', {}, el('h3', { text: title }));
  for (const page of pages) {
    if (pages.length > 1 || page.file) block.append(el('p', { text: String(page.file || ''), className: 'hint' }));
    block.append(el('div', { className: 'preview-grid' }, previewFigure(page.before, 'Avant', light),
      previewFigure(page.after, 'Après (simulé)', light)));
  }
  return block;
}

function analysisBlock(analysis) {
  if (!analysis) return null;
  if (analysis.error) return el('p', { text: `Analyse indisponible : ${analysis.error}`, className: 'hint' });
  const details = el('details', {}, el('summary', { text: 'Analyse de Copilot' }),
    el('p', { text: analysis.summary || '' }));
  const findings = el('ul', { className: 'changes' });
  for (const finding of analysis.findings || []) {
    findings.append(el('li', { text: `[${finding.severity}] ${(finding.references || []).join(', ')} : ${finding.observation}` }));
  }
  details.append(findings);
  if ((analysis.ungrounded_references || []).length) {
    details.append(el('p', { text: `Références citées mais absentes du schéma : ${analysis.ungrounded_references.join(', ')}`, className: 'hint' }));
  }
  return details;
}

function readingBlock(reading) {
  if (!reading) return null;
  const details = el('details', { attrs: { open: '' } },
    el('summary', { text: 'Lecture de la photo (peut contenir des erreurs)' }),
    el('p', { text: reading.summary || '' }));
  if (!reading.is_circuit) return details;
  const table = el('table', {},
    el('thead', {}, el('tr', {}, el('th', { text: 'Réf.' }), el('th', { text: 'Composant' }), el('th', { text: 'Valeur' }))));
  const rows = el('tbody');
  for (const item of reading.components || []) {
    rows.append(el('tr', {}, el('td', { text: item.reference }), el('td', { text: item.kind }), el('td', { text: item.value })));
  }
  table.append(rows);
  details.append(table, el('h3', { text: 'Connexions lues' }));
  const links = el('ul', { className: 'changes' });
  for (const link of reading.connections || []) links.append(el('li', { text: link }));
  details.append(links);
  if ((reading.uncertainties || []).length) {
    const doubts = el('ul', { className: 'changes' });
    for (const note of reading.uncertainties) doubts.append(el('li', { text: note }));
    details.append(el('h3', { text: 'Points incertains' }), doubts);
  }
  if ((reading.dropped || []).length) {
    details.append(el('p', { text: `${reading.dropped.length} élément(s) illisible(s) ou invalide(s) ignoré(s) : ${reading.dropped.join(' ; ')}`, className: 'hint' }));
  }
  return details;
}

function photoThumb(imageId) {
  return el('img', { className: 'photo-thumb', attrs: { src: `/images/${encodeURIComponent(imageId)}`, alt: 'Photo envoyée' } });
}

function importsBlock(imports) {
  if (!imports || !imports.length) return null;
  const block = el('div', {}, el('h3', { text: 'Éléments ajoutés aux bibliothèques du projet' }));
  for (const item of imports) {
    const label = `${PART_KINDS[item.kind] || item.kind} ${item.lib_id} (source : ${item.source})`;
    const entry = el('div', { className: 'box' }, el('strong', { text: label }));
    if (item.attribution) entry.append(el('p', { text: item.attribution, className: 'hint' }));
    if (item.kind === 'footprint' && /^[0-9a-f]{64}$/.test(item.part_id)) {
      entry.append(el('img', { className: 'preview light', attrs: { src: `/parts/${item.part_id}/preview`, alt: `Dessin de ${item.lib_id}` } }));
    }
    block.append(entry);
  }
  block.append(el('p', { text: 'Vérifiez la licence et la source de ces fichiers avant de les utiliser dans un produit.', className: 'hint' }));
  return block;
}

async function decide(view, approved, acceptRisk, message, buttons) {
  if (state.busy) return;
  state.busy = true;
  buttons.forEach((button) => { button.disabled = true; });
  try {
    await api(`/runs/${encodeURIComponent(view.run_id)}/decision`, 'POST', {
      approved,
      proposal_id: view.review.proposal_id,
      accept_editor_risk: acceptRisk,
    });
    state.rendered = '';
    await refresh();
  } catch (error) {
    setMessage(message, error.message);
    buttons.forEach((button) => { button.disabled = false; });
  } finally {
    state.busy = false;
  }
}

function renderReview(view, body) {
  const review = view.review;
  body.append(el('p', { text: review.summary || '', className: 'summary' }));

  body.append(el('h3', { text: 'Modifications prévues' }), changeList(review.changes));
  const imported = importsBlock(review.imports);
  if (imported) body.append(imported);
  if (review.domain === 'pcb') {
    body.append(el('h3', { text: 'Contrôle DRC (simulé sur une copie)' }),
      ercTable(review.drc_before, review.drc_after, 'Contrôle DRC'));
    const preview = previewBlock(review.preview, 'Aperçu de la carte (cuivre et sérigraphie)');
    if (preview) body.append(preview);
  } else {
    body.append(el('h3', { text: 'Contrôle ERC (simulé sur une copie)' }), ercTable(review.erc_before, review.erc_after));
    const preview = previewBlock(review.preview, 'Aperçu du schéma (pages modifiées)', true);
    if (preview) body.append(preview);
  }

  const fresh = review.new_violations || [];
  if (fresh.length) {
    const list = el('ul', { className: 'changes' });
    for (const violation of fresh) list.append(el('li', { text: `${violation.type} : ${(violation.items || []).join(', ')}` }));
    body.append(el('div', { className: 'box warn' }, el('strong', { text: 'Nouvelles violations introduites par ce plan' }), list));
  }

  const editor = review.editor || {};
  body.append(el('h3', { text: 'Éditeur KiCad' }),
    el('p', { text: `${editor.status || 'inconnu'}${editor.detail ? ` — ${editor.detail}` : ''}` }));

  const analysis = analysisBlock(review.analysis);
  if (analysis) body.append(analysis);
  const reading = readingBlock(review.reading);
  if (reading) body.append(reading);

  const message = el('p', { className: 'notice', attrs: { role: 'alert' } });
  const apply = el('button', { text: review.undo ? 'Restaurer le fichier' : 'Appliquer au fichier', className: 'primary', attrs: { type: 'button' } });
  const decline = el('button', { text: 'Refuser', attrs: { type: 'button' } });
  let risk = null;

  if (review.editor_risk) {
    risk = el('input', { attrs: { type: 'checkbox', id: 'accept-risk' } });
    body.append(el('div', { className: 'box warn' },
      el('p', { text: 'KiCad peut avoir ce projet ouvert : enregistrer depuis l\u2019éditeur écraserait cette modification.' }),
      el('label', { className: 'inline', attrs: { for: 'accept-risk' } }, risk,
        document.createTextNode(' J\u2019ai fermé KiCad, ou j\u2019accepte ce risque.'))));
    apply.disabled = true;
    risk.addEventListener('change', () => { apply.disabled = !risk.checked || state.busy; });
  }

  apply.addEventListener('click', () => decide(view, true, Boolean(risk && risk.checked), message, [apply, decline]));
  decline.addEventListener('click', () => decide(view, false, false, message, [apply, decline]));
  body.append(el('div', { className: 'actions' }, apply, decline), message);
}

function renderOutcome(view, body) {
  const outcome = view.outcome;
  const tone = ['applied', 'undone', 'image_analyzed'].includes(outcome.status) ? 'good' : ['rolled_back', 'plan_failed', 'refused'].includes(outcome.status) ? 'bad' : '';
  const box = el('div', { className: `box ${tone}` },
    el('strong', { text: OUTCOME_LABELS[outcome.status] || outcome.status }));
  for (const field of ['reason', 'error', 'detail', 'question']) {
    if (outcome[field]) box.append(el('p', { text: outcome[field] }));
  }
  body.append(box);
  const reading = readingBlock(outcome.reading);
  if (reading) body.append(reading);
  if (outcome.status === 'image_analyzed' && view.image_id) renderReproduce(view, body);
  if (outcome.changes) body.append(el('h3', { text: outcome.status === 'undone' ? 'Retour en arrière' : 'Modifications appliquées' }), changeList(outcome.changes));
  if (outcome.erc_after) body.append(el('h3', { text: 'Contrôle ERC' }), ercTable(outcome.erc_before, outcome.erc_after));
  if (outcome.drc_after) body.append(el('h3', { text: 'Contrôle DRC' }), ercTable(outcome.drc_before, outcome.drc_after, 'Contrôle DRC'));
  if (outcome.backup) {
    const label = outcome.status === 'undone' ? 'Copie du fichier avant l\u2019annulation : ' : 'Sauvegarde de l\u2019original : ';
    body.append(el('p', { className: 'hint' }, document.createTextNode(label), el('code', { text: outcome.backup })));
  }
  if ((outcome.files || []).length > 1) {
    const list = el('ul', { className: 'changes' });
    for (const item of outcome.files) {
      const what = item.created ? 'créé' : item.removed ? 'supprimé' : 'modifié';
      list.append(el('li', { text: `${item.file} : ${what}${item.backup ? ` (sauvegarde ${baseName(item.backup)})` : ''}` }));
    }
    body.append(el('h3', { text: 'Fichiers touchés' }), list);
  }
  if (view.undo) renderUndo(view, body);
}

function renderReproduce(view, body) {
  const message = el('p', { className: 'notice', attrs: { role: 'alert' } });
  const reproduce = el('button', { text: 'Préparer la reproduction dans KiCad', className: 'primary', attrs: { type: 'button' } });
  reproduce.addEventListener('click', async () => {
    reproduce.disabled = true;
    try {
      const run = await api('/runs', 'POST', {
        schematic: view.schematic, image_id: view.image_id, request: PHOTO_REPRODUCE_TEXT,
      });
      select(run.run_id);
    } catch (error) {
      setMessage(message, error.message);
      reproduce.disabled = false;
    }
  });
  body.append(el('div', { className: 'actions' }, reproduce),
    el('p', { text: 'Prépare un plan à partir de cette lecture ; vous le vérifierez et le validerez avant toute écriture.', className: 'hint' }), message);
}

function renderUndo(view, body) {
  const message = el('p', { className: 'notice', attrs: { role: 'alert' } });
  const undo = el('button', { text: 'Annuler cette modification', attrs: { type: 'button' } });
  undo.disabled = !view.undo.available;
  undo.addEventListener('click', async () => {
    undo.disabled = true;
    try {
      const run = await api('/runs', 'POST', { schematic: view.schematic, undo_run_id: view.run_id });
      select(run.run_id);
    } catch (error) {
      setMessage(message, error.message);
      undo.disabled = false;
    }
  });
  body.append(el('h3', { text: 'Annulation' }), undo);
  if (view.undo.reason) body.append(el('p', { text: view.undo.reason, className: 'hint' }));
  else body.append(el('p', { text: 'Restaure le fichier tel qu\u2019il était avant cette modification, après votre validation.', className: 'hint' }));
  body.append(message);
}

function renderDetail(view) {
  const signature = [view.run_id, view.status, view.review ? view.review.proposal_id : '',
    view.outcome ? view.outcome.status : '', view.error || '',
    view.undo ? `${view.undo.available}:${view.undo.reason}` : ''].join('|');
  if (signature === state.rendered) return;
  state.rendered = signature;

  const body = $('detail-body');
  body.replaceChildren();
  body.append(el('h3', { text: requestTitle(view.request), className: 'detail-title' }),
    el('p', { text: view.schematic, className: 'path' }),
    badge(STATUS_LABELS[view.status] || view.status, view.status));
  if (view.image_id) body.append(photoThumb(view.image_id));

  if (view.status === 'running') body.append(el('p', { text: 'Calcul en cours, cette page se met à jour toute seule.', className: 'hint' }));
  if (view.status === 'awaiting_validation') renderReview(view, body);
  else if (view.status === 'finished') renderOutcome(view, body);
  else if (view.error) body.append(el('div', { className: 'box bad' }, el('p', { text: view.error })));
}

async function refreshSelected() {
  if (!state.selected) return;
  try {
    renderDetail(await api(`/runs/${encodeURIComponent(state.selected)}`));
  } catch (error) {
    if (error.status === 404) {
      state.selected = null;
      state.rendered = '';
      $('detail-body').replaceChildren(el('p', { text: 'Demande introuvable.', className: 'hint' }));
    } else {
      setMessage($('connection'), error.message);
    }
  }
}

async function refresh() {
  try {
    renderList(await api('/runs'));
    setMessage($('connection'), '');
  } catch (error) {
    setMessage($('connection'), error.message);
    return;
  }
  await refreshSelected();
}

function select(runId) {
  state.selected = runId;
  state.rendered = '';
  refresh();
}

$('run-form').addEventListener('submit', (event) => {
  event.preventDefault();
  submitRun(false);
});

$('analyze-photo').addEventListener('click', () => submitRun(true));

async function submitRun(imageOnly) {
  const message = $('form-message');
  const schematic = $('schematic').value.trim();
  setMessage(message, '');
  try {
    const payload = {
      schematic,
      request: $('request').value.trim(),
      analyze: $('analyze').checked,
    };
    if (state.photo && !isPcb(schematic)) {
      payload.image_id = state.photo.id;
      payload.image_only = imageOnly;
      payload.reread = $('reread').checked;
      if (!payload.request) payload.request = imageOnly ? PHOTO_ANALYZE_TEXT : PHOTO_REPRODUCE_TEXT;
    }
    if (state.parts.length && !isPcb(schematic)) payload.part_ids = state.parts.map((part) => part.id);
    const run = await api('/runs', 'POST', payload);
    sessionStorage.setItem(SCHEMATIC_KEY, schematic);
    setMessage(message, 'Demande envoyée, calcul en cours.', true);
    select(run.run_id);
  } catch (error) {
    setMessage(message, error.message);
  }
}

function showPhoto() {
  const present = Boolean(state.photo);
  $('photo-box').hidden = !present;
  $('analyze-photo').hidden = !present;
  if (present) {
    $('photo-preview').src = `/images/${encodeURIComponent(state.photo.id)}`;
    $('photo-name').textContent = state.photo.name;
  } else {
    $('photo-preview').removeAttribute('src');
    $('photo').value = '';
    $('reread').checked = false;
  }
}

function setPhoto(photo) {
  state.photo = photo;
  if (photo) sessionStorage.setItem(PHOTO_KEY, JSON.stringify(photo));
  else sessionStorage.removeItem(PHOTO_KEY);
  showPhoto();
}

$('photo').addEventListener('change', async () => {
  const file = $('photo').files[0];
  const message = $('form-message');
  setMessage(message, '');
  if (!file) return;
  if (!PHOTO_TYPES.includes(file.type)) {
    setMessage(message, 'Format non pris en charge : PNG, JPEG ou WebP.');
    $('photo').value = '';
    return;
  }
  if (file.size > MAX_PHOTO_BYTES) {
    setMessage(message, 'Image trop volumineuse (5 Mo maximum).');
    $('photo').value = '';
    return;
  }
  try {
    const stored = await api('/images', 'POST', file);
    setPhoto({ id: stored.image_id, name: file.name.slice(0, 80) });
    setMessage(message, 'Photo enregistrée sur le serveur local. Elle ne part vers Copilot qu\u2019à la prochaine demande.', true);
  } catch (error) {
    setMessage(message, error.message);
    $('photo').value = '';
  }
});

$('photo-remove').addEventListener('click', () => setPhoto(null));
$('photo-preview').addEventListener('error', () => setPhoto(null));

try {
  const saved = JSON.parse(sessionStorage.getItem(PHOTO_KEY) || 'null');
  if (saved && /^[0-9a-f]{64}$/.test(saved.id)) state.photo = { id: saved.id, name: String(saved.name || '') };
} catch (error) {
  state.photo = null;
}
showPhoto();

$('schematic').value = sessionStorage.getItem(SCHEMATIC_KEY) || '';

function showParts() {
  const list = $('parts-list');
  list.replaceChildren();
  for (const part of state.parts) {
    list.append(el('li', { text: `${PART_KINDS[part.kind] || part.kind} ${part.name}${part.summary ? ` : ${part.summary}` : ''}` }));
  }
  $('parts-box').hidden = !state.parts.length;
  if (!state.parts.length) $('parts').value = '';
}

function setParts(parts) {
  state.parts = parts;
  sessionStorage.setItem(PARTS_KEY, JSON.stringify(parts));
  showParts();
}

$('parts').addEventListener('change', async () => {
  const message = $('form-message');
  setMessage(message, '');
  const added = [];
  try {
    for (const file of Array.from($('parts').files)) {
      if (file.size > MAX_PART_FILE_BYTES) throw new Error(`${file.name} dépasse 20 Mo.`);
      const stored = await api(`/parts?name=${encodeURIComponent(file.name.slice(0, 100))}`, 'POST', new Blob([file], { type: 'application/octet-stream' }));
      for (const part of stored.parts) added.push({ id: part.part_id, kind: part.kind, name: part.name, summary: part.summary });
    }
    const known = new Set(state.parts.map((part) => part.id));
    setParts([...state.parts, ...added.filter((part) => !known.has(part.id))]);
    if (added.length) setMessage(message, 'Fichiers vérifiés par KiCad et gardés sur le serveur local. Dites dans la demande ce qu\u2019il faut en faire.', true);
  } catch (error) {
    setMessage(message, error.message);
  }
  $('parts').value = '';
});

$('parts-clear').addEventListener('click', () => setParts([]));

try {
  const savedParts = JSON.parse(sessionStorage.getItem(PARTS_KEY) || '[]');
  state.parts = Array.isArray(savedParts) ? savedParts.filter((part) => /^[0-9a-f]{64}$/.test(part.id)).slice(0, 16) : [];
} catch (error) {
  state.parts = [];
}
showParts();

function showTools() {
  const pcb = isPcb($('schematic').value);
  $('schematic-tools').hidden = pcb;
  if (pcb) {
    $('analyze').checked = false;
    $('analyze-photo').hidden = true;
  } else {
    showPhoto();
  }
}

$('schematic').addEventListener('input', showTools);
showTools();

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
