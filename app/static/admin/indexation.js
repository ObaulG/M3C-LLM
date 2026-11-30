// Administration - Indexation des Documents
// Version simplifiée : indexation de TOUS les documents

const API_BASE = '';

// Variables globales pour SSE
let currentJobId = null;
let eventSource = null;

// Initialisation
document.addEventListener('DOMContentLoaded', function() {
    setupRadioButtons();
    loadEmbedders();
    loadIndexingCount();
    loadIndexedDocuments();
    loadIndexationStats();
    loadChunkingStrategies();

    const searchInput = document.getElementById('docsSearchInput');
    if (searchInput) {
        searchInput.addEventListener('input', renderDocsSelection);
    }

    // Les champs de découpage repassent en mode "nouvelle stratégie" si édités à la main
    const chunkSizeInput = document.getElementById('chunkSize');
    const chunkOverlapInput = document.getElementById('chunkOverlap');
    if (chunkSizeInput) chunkSizeInput.addEventListener('input', onChunkParamEdited);
    if (chunkOverlapInput) chunkOverlapInput.addEventListener('input', onChunkParamEdited);
});

// Charge les stratégies de chunking existantes : alimente le sélecteur
// (réutilisation d'une stratégie) et la liste affichée (avec nb de chunks).
// Plusieurs stratégies peuvent coexister : chaque job avec des
// chunk_size / chunk_overlap inédits en crée une nouvelle.
let availableChunkingStrategies = [];

async function loadChunkingStrategies() {
    const list = document.getElementById('existingStrategiesList');
    const select = document.getElementById('existingStrategySelect');
    if (!list && !select) return;
    try {
        const response = await fetch(`${API_BASE}/api/chunking-strategies`);
        if (!response.ok) {
            renderChunkingStrategiesError(`HTTP ${response.status}`);
            return;
        }
        const data = await response.json();
        availableChunkingStrategies = data.strategies || [];

        if (select) {
            const current = select.value;
            select.innerHTML = '';
            const defaultOption = document.createElement('option');
            defaultOption.value = '';
            defaultOption.textContent = '— Nouvelle stratégie (avec les valeurs ci-dessus) —';
            select.appendChild(defaultOption);
            availableChunkingStrategies.forEach(s => {
                const option = document.createElement('option');
                option.value = s.id;
                option.textContent = `${s.label} (${s.chunks_count ?? 0} chunks)`;
                select.appendChild(option);
            });
            if (current && availableChunkingStrategies.some(s => String(s.id) === current)) {
                select.value = current;
            }
        }

        if (list) {
            list.innerHTML = '';
            availableChunkingStrategies.forEach(s => {
                const li = document.createElement('li');
                li.textContent = `${s.label} — ${s.chunks_count ?? 0} chunks`;
                list.appendChild(li);
            });
            if (availableChunkingStrategies.length === 0) {
                list.innerHTML = '<li>Aucune stratégie définie pour le moment</li>';
            }
        }
    } catch (error) {
        console.warn('Impossible de charger les stratégies de chunking:', error);
        renderChunkingStrategiesError(String(error));
    }
}

// Affiche un état d'erreur visible (au lieu d'une liste vide silencieuse)
function renderChunkingStrategiesError(message) {
    availableChunkingStrategies = [];
    const list = document.getElementById('existingStrategiesList');
    const select = document.getElementById('existingStrategySelect');
    if (select) {
        select.innerHTML = '';
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = `Stratégies indisponibles (${message})`;
        select.appendChild(opt);
    }
    if (list) {
        list.innerHTML = '';
        const li = document.createElement('li');
        li.textContent = `Impossible de charger les stratégies (${message}).`;
        list.appendChild(li);
    }
}

// Quand une stratégie existante est choisie, on renseigne les champs
// taille / recouvrement avec ses paramètres.
function onExistingStrategyChange() {
    const select = document.getElementById('existingStrategySelect');
    if (!select || !select.value) return;
    const strategy = availableChunkingStrategies.find(s => String(s.id) === select.value);
    if (!strategy) return;
    const chunkSizeInput = document.getElementById('chunkSize');
    const chunkOverlapInput = document.getElementById('chunkOverlap');
    if (chunkSizeInput && strategy.chunk_size != null) chunkSizeInput.value = strategy.chunk_size;
    if (chunkOverlapInput && strategy.overlap != null) chunkOverlapInput.value = strategy.overlap;
}

// Si l'utilisateur modifie manuellement les valeurs, on repasse en mode
// "nouvelle stratégie" (le sélecteur est remis à vide).
function onChunkParamEdited() {
    const select = document.getElementById('existingStrategySelect');
    if (select && select.value) select.value = '';
}

// ============================================================================
// GESTION DES EMBEDDERS
// ============================================================================

let availableEmbedders = [];
let availableDocuments = [];
let selectedResourceIds = new Set();

async function loadEmbedders() {
    try {
        const response = await fetch(`${API_BASE}/api/embedders`);
        if (!response.ok) {
            console.warn('Impossible de charger les embedders:', response.status);
            // Masquer le sélecteur si l'API n'est pas disponible
            const select = document.getElementById('embedderSelect');
            if (select) {
                select.innerHTML = '<option value="">Embedders non disponibles</option>';
            }
            return;
        }
        
        availableEmbedders = await response.json();
        populateEmbedderSelect();
    } catch (error) {
        console.error('Erreur lors du chargement des embedders:', error);
        const select = document.getElementById('embedderSelect');
        if (select) {
            select.innerHTML = '<option value="">Erreur de chargement</option>';
        }
    }
}

async function loadIndexingCount() {
    try {
        const response = await fetch(`${API_BASE}/api/admin/documents/index/count`);
        if (!response.ok) {
            console.warn('Impossible de charger le compte des documents:', response.status);
            return;
        }
        
        const data = await response.json();
        const badge = document.getElementById('m3cCountBadge');
        if (badge && data.pdf_from_m3c_count !== undefined) {
            badge.textContent = `(${data.pdf_from_m3c_count} documents disponibles)`;
        }
    } catch (error) {
        console.error('Erreur lors du chargement du compte:', error);
    }
}

function populateEmbedderSelect() {
    const select = document.getElementById('embedderSelect');
    if (!select) return;
    
    if (availableEmbedders.length === 0) {
        select.innerHTML = '<option value="">Aucun embedder disponible</option>';
        return;
    }
    
    let html = '';
    // Ajouter un embedder par défaut si disponible
    const defaultEmbedder = availableEmbedders.find(e => e.is_default);
    
    availableEmbedders.forEach(embedder => {
        const isDefault = embedder.is_default;
        html += `<option value="${embedder.model_name}" ${isDefault ? 'selected' : ''}>`;
        html += `${embedder.name} (${embedder.type})`;
        if (embedder.model_name) {
            html += ` - ${embedder.model_name}`;
        }
        if (embedder.dimension) {
            html += ` [${embedder.dimension}d]`;
        }
        html += `</option>`;
    });
    
    select.innerHTML = html;
}

function getSelectedEmbedder() {
    const select = document.getElementById('embedderSelect');
    if (select && select.value) {
        return select.value;
    }
    // Retourner le premier embedder par défaut si disponible
    const defaultEmbedder = availableEmbedders.find(e => e.is_default);
    return defaultEmbedder ? defaultEmbedder.name : null;
}

// ============================================================================
// GESTION DES OPTIONS D'INDEXATION
// ============================================================================

function setupRadioButtons() {
    const options = document.querySelectorAll('.indexation-option');
    options.forEach(option => {
        option.addEventListener('click', function() {
            // Sélectionner cette option
            options.forEach(o => o.classList.remove('selected'));
            this.classList.add('selected');
            
            // Afficher/masquer les paramètres de chunk
            const radio = this.querySelector('input[type="radio"]');
            radio.checked = true;
            updateChunkParametersVisibility(radio.value);
        });
    });
}

function updateChunkParametersVisibility(type) {
    const paramsDiv = document.getElementById('chunkParameters');
    if (type === 'all-with-text' || type === 'pdf-from-m3c') {
        paramsDiv.style.display = 'block';
    } else {
        paramsDiv.style.display = 'none';
    }

    const selectionDiv = document.getElementById('docsSelectionSection');
    if (selectionDiv) {
        const show = type === 'selected-metadata';
        selectionDiv.style.display = show ? 'block' : 'none';
        if (show && availableDocuments.length === 0) {
            loadAvailableDocuments();
        }
    }
}

// ============================================================================
// INDEXATION
// ============================================================================

async function startIndexation() {
    const indexType = document.querySelector('input[name="indexType"]:checked').value;
    
    if (indexType === 'all-with-text' || indexType === 'pdf-from-m3c') {
        const chunkSize = parseInt(document.getElementById('chunkSize').value);
        const chunkOverlap = parseInt(document.getElementById('chunkOverlap').value);
        
        if (isNaN(chunkSize) || chunkSize < 100 || chunkSize > 10000) {
            showError('La taille des chunks doit être comprise entre 100 et 10000 caractères');
            return;
        }
        
        if (isNaN(chunkOverlap) || chunkOverlap < 0 || chunkOverlap >= chunkSize) {
            showError('Le recouvrement doit être positif et inférieur à la taille des chunks');
            return;
        }
    }
    
    const selectedEmbedder = getSelectedEmbedder();
    
    if (indexType === 'selected-metadata' && selectedResourceIds.size === 0) {
        showError('Sélectionnez au moins un document dans la liste');
        return;
    }
    
    showLoading(true);
    updateProgress(0, 'Préparation...');
    
    try {
        const requestBody = {
            indexation_type: indexType,
            // pour toute indexation de contenu (PDF ou extracted_text), on envoie
            // les valeurs saisies (ou celles de la stratégie existante choisie)
            chunk_size: parseInt(document.getElementById('chunkSize').value),
            chunk_overlap: parseInt(document.getElementById('chunkOverlap').value)
        };

        // Si une stratégie existante est sélectionnée, on la passe telle quelle
        // (le serveur réutilise ses chunk_size / overlap)
        const strategySelect = document.getElementById('existingStrategySelect');
        if (strategySelect && strategySelect.value !== '') {
            requestBody.chunking_strategy_id = parseInt(strategySelect.value);
        }

        // Ajouter l'embedder si sélectionné
        if (selectedEmbedder) {
            requestBody.embedder_name = selectedEmbedder;
        }
        
        if (indexType === 'selected-metadata') {
            requestBody.resource_ids = Array.from(selectedResourceIds);
        }
        
        const response = await fetch(`${API_BASE}/api/admin/documents/index`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(requestBody)
        });
        
        if (!response.ok) throw new Error(`HTTP: ${response.status}`);
        
        const data = await response.json();
        
        // Extraire le job_id de la réponse
        let jobId = null;
        if (data.errors && data.errors.length > 0) {
            // Le job_id est dans le message d'erreur (format: "Job XXX démarré...")
            const match = data.errors[0].match(/Job ([a-f0-9\-]+) démarré/);
            if (match) {
                jobId = match[1];
            }
        }
        // Sinon, vérifier si la réponse contient directement un job_id
        if (!jobId && data.job_id) {
            jobId = data.job_id;
        }
        
        // S'abonner aux événements SSE si on a un job_id
        if (jobId) {
            subscribeToJobEvents(jobId);
            // Ne pas appeler showLoading(false) ici, car le job est en cours
            // La fonction SSE gérera l'affichage de fin
        } else {
            showLoading(false);
        }
        
        displayResults(data);
    } catch (error) {
        showLoading(false);
        console.error('Erreur indexation:', error);
        showError('Erreur lors de l\'indexation: ' + error.message);
    }
}

function displayResults(data) {
    const container = document.getElementById('resultsContainer');
    const card = document.createElement('div');
    
    let className = 'result-card';
    let title = '✅ Indexation terminée';
    
    if (data.errors && data.errors.length > 0) {
        className += ' warning';
        title = '⚠️ Indexation partielle';
    }
    
    if (!data.success) {
        className += ' error';
        title = '❌ Erreur d\'indexation';
    }
    
    card.className = className;
    
    let html = `
        <div class="result-header">
            <div class="result-title">${title}</div>
            <div class="result-time">${new Date(data.timestamp).toLocaleTimeString()}</div>
        </div>
        <div class="result-details">
            <p><strong>Documents traités:</strong> ${data.processed_documents}</p>
            <p><strong>Chunks créés:</strong> ${data.chunks_created}</p>
            <p><strong>Embeddings générés:</strong> ${data.embeddings_generated}</p>
    `;
    
    if (data.chunks_by_document && Object.keys(data.chunks_by_document).length > 0) {
        html += '<p style="margin-top: 10px;"><strong>Détails par document:</strong></p>';
        html += '<div style="margin-left: 10px;">';
        const maxShow = 10;
        let shown = 0;
        for (const [docId, chunkCount] of Object.entries(data.chunks_by_document)) {
            if (shown >= maxShow) {
                html += `<div class="result-item">... et ${Object.keys(data.chunks_by_document).length - maxShow} autres</div>`;
                break;
            }
            html += `<div class="result-item">- ${docId}: ${chunkCount} ${chunkCount === 1 ? 'chunk' : 'chunks'}</div>`;
            shown++;
        }
        html += '</div>';
    }
    
    if (data.errors && data.errors.length > 0) {
        html += '<p style="margin-top: 10px;"><strong>Erreurs:</strong></p>';
        data.errors.forEach(error => {
            html += `<div class="error-item">- ${error}</div>`;
        });
    }
    
    html += '</div>';
    card.innerHTML = html;
    container.innerHTML = '';
    container.appendChild(card);
    card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

// ============================================================================
// UTILITAIRES D'AFFICHAGE
// ============================================================================

function showLoading(show) {
    const loading = document.getElementById('loadingIndicator');
    if (loading) loading.classList.toggle('active', show);
}

function updateProgress(percentage, message) {
    const progressFill = document.getElementById('progressFill');
    const progressText = document.getElementById('progressText');
    if (progressFill) progressFill.style.width = `${Math.min(100, Math.max(0, percentage))}%`;
    if (progressText) progressText.textContent = `${Math.round(percentage)}%`;
}

function showError(message) {
    const container = document.getElementById('resultsContainer');
    if (container) {
        container.innerHTML = `
            <div class="result-card error">
                <div class="result-header">
                    <div class="result-title">❌ Erreur</div>
                </div>
                <div class="result-details">
                    <p>${message}</p>
                </div>
            </div>
        `;
    }
    console.error(message);
}

function showSuccess(message) {
    const container = document.getElementById('resultsContainer');
    if (container) {
        container.innerHTML = `
            <div class="result-card success">
                <div class="result-header">
                    <div class="result-title">✅ Succès</div>
                </div>
                <div class="result-details">
                    <p>${message}</p>
                </div>
            </div>
        `;
    }
}

// ==========================================================================
// SERVER-SENT EVENTS (SSE)
// ==========================================================================

function subscribeToJobEvents(jobId) {
    // Fermer la connexion existante
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    
    currentJobId = jobId;
    const eventUrl = `${API_BASE}/api/admin/documents/index/job/${jobId}/events`;
    eventSource = new EventSource(eventUrl);
    
    eventSource.onopen = function() {
        console.log(`[SSE] Connecté au job ${jobId}`);
    };
    
    eventSource.onerror = function(error) {
        console.error('[SSE] Erreur:', error);
        showLoading(false);
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        showError(`Erreur de connexion SSE pour le job ${jobId}`);
    };
    
    eventSource.addEventListener('job_completed', function(event) {
        const data = JSON.parse(event.data);
        console.log('[SSE] Job terminé:', data);
        
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        
        showLoading(false);
        
        if (data.status === 'completed') {
            showSuccess(`✅ Job ${data.job_id} terminé! ${data.processed_items}/${data.total_items} documents traités`);
        } else {
            showError(`❌ Job ${data.job_id} terminé avec erreurs. ${data.processed_items}/${data.total_items} documents traités`);
        }
        loadIndexedDocuments();
        loadIndexationStats();
        // recharger les stratégies (le nb de chunks de chaque stratégie a pu changer)
        loadChunkingStrategies();
    });
}

// ============================================================================
// STATISTIQUES D'INDEXATION (SIDEBAR)
// ============================================================================

const COLLECTION_TYPE_LABELS = {
    metadata: 'Métadonnées',
    content: 'Contenu (chunks)',
    questions: 'Questions',
    other: 'Autre'
};

async function loadIndexationStats() {
    const container = document.getElementById('indexationStats');
    if (!container) return;

    const refreshBtn = document.getElementById('statsRefreshBtn');
    if (refreshBtn) refreshBtn.disabled = true;

    try {
        const response = await fetch(`${API_BASE}/api/admin/documents/index/stats`);
        if (!response.ok) {
            container.innerHTML = `<p class="stats-error">Impossible de charger les statistiques (HTTP ${response.status}).</p>`;
            return;
        }

        const data = await response.json();
        renderIndexationStats(data);
    } catch (error) {
        console.error('Erreur lors du chargement des statistiques:', error);
        container.innerHTML = '<p class="stats-error">Erreur lors du chargement des statistiques.</p>';
    } finally {
        if (refreshBtn) refreshBtn.disabled = false;
    }
}

function renderIndexationStats(data) {
    const container = document.getElementById('indexationStats');
    if (!container) return;

    const docs = data.documents || {};
    let html = `
        <div class="stats-doc-grid">
            <div class="stats-doc-item">
                <div class="value">${docs.indexed_documents ?? 0}</div>
                <div class="label">Documents indexés</div>
            </div>
            <div class="stats-doc-item">
                <div class="value">${docs.total_chunks ?? 0}</div>
                <div class="label">Chunks créés</div>
            </div>
            <div class="stats-doc-item">
                <div class="value">${docs.content_indexed_documents ?? 0}</div>
                <div class="label">Docs (contenu)</div>
            </div>
            <div class="stats-doc-item">
                <div class="value">${docs.metadata_indexed_documents ?? 0}</div>
                <div class="label">Docs (métadonnées)</div>
            </div>
        </div>
    `;

    const collections = data.collections || [];
    html += `<div class="stats-collections-title">Collections Qdrant (${collections.length})</div>`;

    if (collections.length === 0) {
        html += '<p class="stats-empty">Aucune collection Qdrant.</p>';
    } else {
        collections.forEach(col => {
            const typeLabel = COLLECTION_TYPE_LABELS[col.type] || COLLECTION_TYPE_LABELS.other;
            html += `
                <div class="stats-collection-item">
                    <div class="name">${escapeHtml(col.name)}</div>
                    <div class="details">${col.points_count} point(s)${col.dimension ? ` · ${col.dimension}d` : ''}${col.status ? ` · ${escapeHtml(String(col.status))}` : ''}</div>
                    <span class="badge ${escapeHtml(col.type)}">${typeLabel}</span>
                </div>
            `;
        });
    }

    container.innerHTML = html;
}

// ============================================================================
// SÉLECTION DE DOCUMENTS (métadonnées)
// ============================================================================

async function loadAvailableDocuments() {
    const container = document.getElementById('docsSelectionList');
    if (!container) return;

    try {
        const response = await fetch(`${API_BASE}/api/admin/documents/index/documents-status`);
        if (!response.ok) {
            container.innerHTML = `<p class="indexed-docs-empty">Impossible de charger les documents (HTTP ${response.status}).</p>`;
            return;
        }

        const data = await response.json();
        availableDocuments = data.documents || [];
        renderDocsSelection();
    } catch (error) {
        console.error('Erreur lors du chargement des documents:', error);
        container.innerHTML = `<p class="indexed-docs-empty">Erreur lors du chargement des documents.</p>`;
    }
}

function renderDocsSelection() {
    const container = document.getElementById('docsSelectionList');
    if (!container) return;

    if (availableDocuments.length === 0) {
        container.innerHTML = `<p class="indexed-docs-empty">Aucun document disponible.</p>`;
        updateSelectionCount();
        return;
    }

    const searchTerm = (document.getElementById('docsSearchInput')?.value || '').trim().toLowerCase();
    const filtered = availableDocuments.filter(doc => {
        if (!searchTerm) return true;
        const rid = String(doc.resource_id).toLowerCase();
        const title = (doc.title || '').toLowerCase();
        const creator = (doc.creator || '').toLowerCase();
        return rid.includes(searchTerm) || title.includes(searchTerm) || creator.includes(searchTerm);
    });

    if (filtered.length === 0) {
        container.innerHTML = `<p class="indexed-docs-empty">Aucun document ne correspond à la recherche.</p>`;
        updateSelectionCount();
        return;
    }

    let rows = '';
    filtered.forEach(doc => {
        const rid = String(doc.resource_id);
        const checked = selectedResourceIds.has(rid) ? 'checked' : '';
        const title = doc.title ? escapeHtml(doc.title) : `<em>resource ${escapeHtml(rid)}</em>`;
        const creator = doc.creator ? escapeHtml(doc.creator) : '—';
        const metadataBadge = doc.metadata_indexed
            ? '<span class="badge success">✅ MD indexées</span>'
            : '<span class="badge danger">❌ MD non indexées</span>';
        rows += `
            <tr>
                <td style="width: 30px;"><input type="checkbox" class="doc-select-checkbox" value="${escapeHtml(rid)}" ${checked} onchange="toggleDocSelection('${escapeHtml(rid)}', this.checked)"></td>
                <td>${escapeHtml(rid)}</td>
                <td>${title}<div style="font-size: 12px; color: #666;">${creator}</div></td>
                <td>${metadataBadge}</td>
            </tr>
        `;
    });

    container.innerHTML = `
        <table>
            <thead>
                <tr>
                    <th></th>
                    <th>Resource ID</th>
                    <th>Document</th>
                    <th>État métadonnées</th>
                </tr>
            </thead>
            <tbody>${rows}</tbody>
        </table>
    `;
    updateSelectionCount();
}

function toggleDocSelection(resourceId, isChecked) {
    if (isChecked) {
        selectedResourceIds.add(String(resourceId));
    } else {
        selectedResourceIds.delete(String(resourceId));
    }
    updateSelectionCount();
}

function selectAllDocs(selectAll) {
    const searchTerm = (document.getElementById('docsSearchInput')?.value || '').trim().toLowerCase();
    const filtered = availableDocuments.filter(doc => {
        if (!searchTerm) return true;
        const rid = String(doc.resource_id).toLowerCase();
        const title = (doc.title || '').toLowerCase();
        const creator = (doc.creator || '').toLowerCase();
        return rid.includes(searchTerm) || title.includes(searchTerm) || creator.includes(searchTerm);
    });

    filtered.forEach(doc => {
        const rid = String(doc.resource_id);
        if (selectAll) {
            selectedResourceIds.add(rid);
        } else {
            selectedResourceIds.delete(rid);
        }
    });

    renderDocsSelection();
}

function updateSelectionCount() {
    const countEl = document.getElementById('docsSelectionCount');
    if (countEl) {
        countEl.textContent = `${selectedResourceIds.size} sélectionné(s)`;
    }
    const badge = document.getElementById('selectionCountBadge');
    if (badge) {
        badge.textContent = selectedResourceIds.size > 0 ? `(${selectedResourceIds.size} document(s) sélectionné(s))` : '';
    }
}

// ============================================================================
// LISTE DES DOCUMENTS INDEXÉS
// ============================================================================

async function loadIndexedDocuments() {
    const container = document.getElementById('indexedDocumentsContainer');
    if (!container) return;

    const refreshBtn = document.getElementById('refreshDocsBtn');
    if (refreshBtn) refreshBtn.disabled = true;

    try {
        const response = await fetch(`${API_BASE}/api/admin/documents/index/documents-status`);
        if (!response.ok) {
            container.innerHTML = `<p class="indexed-docs-empty">Impossible de charger les documents indexés (HTTP ${response.status}).</p>`;
            return;
        }

        const data = await response.json();
        availableDocuments = data.documents || [];
        renderIndexedDocuments(data);
        renderDocsSelection();
    } catch (error) {
        console.error('Erreur lors du chargement des documents indexés:', error);
        container.innerHTML = `<p class="indexed-docs-empty">Erreur lors du chargement des documents indexés.</p>`;
    } finally {
        if (refreshBtn) refreshBtn.disabled = false;
    }
}

function renderIndexedDocuments(data) {
    const container = document.getElementById('indexedDocumentsContainer');
    if (!container) return;

    if (!data.documents || data.documents.length === 0) {
        container.innerHTML = `<p class="indexed-docs-empty">Aucun document n'a encore été indexé.</p>`;
        return;
    }

    let rows = '';
    data.documents.forEach(doc => {
        const title = doc.title ? escapeHtml(doc.title) : `<em>resource ${escapeHtml(String(doc.resource_id))}</em>`;
        const creator = doc.creator ? escapeHtml(doc.creator) : '—';

        let embedders = '—';
        if (doc.content_embedders && doc.content_embedders.length > 0) {
            embedders = doc.content_embedders.map(e => `<span class="badge">${escapeHtml(e)}</span>`).join('');
        }

        const metadataBadge = doc.metadata_indexed
            ? '<span class="badge success">✅ Métadonnées indexées</span>'
            : '<span class="badge danger">❌ Métadonnées non indexées</span>';

        let metadataEmbedders = '';
        if (doc.metadata_indexed && doc.metadata_embedders && doc.metadata_embedders.length > 0) {
            metadataEmbedders = '<div style="margin-top: 4px;">' +
                doc.metadata_embedders.map(e => `<span class="badge">${escapeHtml(e)}</span>`).join('') +
                '</div>';
        }

        rows += `
            <tr>
                <td>${escapeHtml(String(doc.resource_id))}</td>
                <td>${title}<div style="font-size: 12px; color: #666;">${creator}</div></td>
                <td>${doc.chunks_count}</td>
                <td>${embedders}</td>
                <td>${metadataBadge}${metadataEmbedders}</td>
            </tr>
        `;
    });

    container.innerHTML = `
        <table class="indexed-docs-table">
            <thead>
                <tr>
                    <th>Resource ID</th>
                    <th>Document</th>
                    <th>Chunks</th>
                    <th>Embedders (contenu)</th>
                    <th>Métadonnées</th>
                </tr>
            </thead>
            <tbody>${rows}</tbody>
        </table>
    `;
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}
