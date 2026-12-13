// ==========================================
// ui.js - Интерфейс, Чат и Уведомления
// ==========================================

function cleanSpeechMarkers(text) {
    if (!text) return '';
    return String(text)
        .replace(/<\s*no\s*speech\s*>/gi, '')
        .replace(/\{\s*pause\s*\}/gi, '')
        .replace(/\s{2,}/g, ' ');
}

function showNotification(msg, type = 'success') { 
    const n = document.getElementById('notification'); 
    document.getElementById('notification-text').textContent = msg; 
    n.className = `notification ${type} show`; 
    setTimeout(() => n.classList.remove('show'), 5000); 
}

function openRegisterModal() { document.getElementById('registerModal').style.display = 'flex'; document.body.style.overflow = 'hidden'; }
function openLoginModal() { document.getElementById('loginModal').style.display = 'flex'; document.body.style.overflow = 'hidden'; }
function closeModals() { document.getElementById('registerModal').style.display = 'none'; document.getElementById('loginModal').style.display = 'none'; document.getElementById('recoveryModal').style.display = 'none'; document.body.style.overflow = ''; }

const EMPTY_CHAT_MARKUP = `
    <div class="empty-chat">
        <div class="empty-logo"><img src="logo.svg" alt=""></div>
        <h2>Что нужно сделать?</h2>
        <p>Напишите задачу или включите микрофон — «Пятница» ответит в этом диалоге.</p>
        <div class="prompt-suggestions" aria-label="Примеры запросов">
            <button type="button" class="prompt-suggestion" data-prompt="Что ты умеешь?">Что ты умеешь?</button>
            <button type="button" class="prompt-suggestion" data-prompt="Как подключить компьютер?">Как подключить компьютер?</button>
            <button type="button" class="prompt-suggestion" data-prompt="Помоги разобраться с задачей">Помоги с задачей</button>
        </div>
    </div>`;

function renderEmptyChat() {
    const chatMessages = document.getElementById('chatMessages');
    if (chatMessages) chatMessages.innerHTML = EMPTY_CHAT_MARKUP;
}

function updateAuthUI() {
    const ab = document.querySelector('.auth-buttons'); if (!ab) return;
    ab.textContent = '';
    if (userLogin) {
        const info = document.createElement('div');
        info.className = 'user-info';
        const span = document.createElement('span');
        span.className = 'user-login';
        span.textContent = userLogin;
        const btn = document.createElement('button');
        btn.className = 'auth-btn logout-btn';
        btn.type = 'button';
        btn.textContent = 'Выйти';
        btn.addEventListener('click', logout);
        info.appendChild(span);
        info.appendChild(btn);
        ab.appendChild(info);
        document.getElementById('clear-history').style.display = 'none';
    } else {
        const regBtn = document.createElement('button');
        regBtn.className = 'auth-btn register-btn';
        regBtn.type = 'button';
        regBtn.textContent = 'Регистрация';
        regBtn.addEventListener('click', openRegisterModal);
        const loginBtn = document.createElement('button');
        loginBtn.className = 'auth-btn login-btn';
        loginBtn.type = 'button';
        loginBtn.textContent = 'Войти';
        loginBtn.addEventListener('click', openLoginModal);
        ab.appendChild(regBtn);
        ab.appendChild(loginBtn);
        document.getElementById('clear-history').style.display = 'flex';
    }
}
async function loadDialogs() {
    const token = localStorage.getItem('token');
    if (!token) { document.getElementById('dialogList').innerHTML = '<div class="dialog-item active" data-id="local"><span>Гостевой диалог</span></div>'; return; }
    try {
        const response = await fetch('/api/get_dialogs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token }) });
        const data = await response.json();
        if (data.status === 'success') {
            renderDialogs(data.dialogs);
            if (data.dialogs.length > 0 && currentDialogId === null) selectDialog(data.dialogs[0].id);
        }
    } catch (e) { console.error("Ошибка загрузки диалогов:", e); }
}

function renderDialogs(dialogs) {
    const list = document.getElementById('dialogList'); list.innerHTML = '';
    dialogs.forEach(d => {
        const div = document.createElement('div');
        div.className = `dialog-item ${d.id === currentDialogId ? 'active' : ''}`;
        div.dataset.id = d.id;
        const nameSpan = document.createElement('span');
        nameSpan.textContent = d.name;
        nameSpan.onclick = () => selectDialog(d.id);
        
        const delBtn = document.createElement('i'); delBtn.className = 'fas fa-trash dialog-delete'; delBtn.title = "Удалить чат";
        delBtn.onclick = (e) => { e.stopPropagation(); if(confirm('Удалить диалог?')) deleteDialog(d.id); };
        
        div.appendChild(nameSpan); div.appendChild(delBtn); list.appendChild(div);
    });
}

async function selectDialog(dialogId) {
    currentDialogId = dialogId;
    document.querySelectorAll('.dialog-item').forEach(el => el.classList.remove('active'));
    const activeEl = document.querySelector(`.dialog-item[data-id="${dialogId}"]`);
    if (activeEl) activeEl.classList.add('active');
    document.getElementById('sidebar').classList.remove('open');
    const token = localStorage.getItem('token'); if (!token) return;
    
    document.getElementById('chatMessages').innerHTML = ''; 
    try {
        const response = await fetch('/api/get_history', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token, dialog_id: dialogId }) });
        const data = await response.json();
        if (data.status === 'success' && data.history) {
            data.history.forEach(msg => {
                if (msg.sender === 'Вы') addMessage('user', msg.text, true, msg.id);
                else {
                    let displayText = ""; 
                    msg.text.split('⸵').forEach(action => { const sep = action.indexOf('|'); displayText += (sep !== -1 ? action.substring(sep + 1).trim() : action) + '\n\n'; });
                    if (displayText.trim()) addMessage('assistant', cleanSpeechMarkers(displayText).trim(), true, msg.id);
                }
            });
            if (data.history.length === 0) renderEmptyChat();
        }
        if (!document.querySelector('#chatMessages .message')) renderEmptyChat();
    } catch (e) { renderEmptyChat(); }
}

function createNewDialog() {
    if (!localStorage.getItem('token')) { openLoginModal(); return; }
    currentDialogId = null; renderEmptyChat();
    document.querySelectorAll('.dialog-item').forEach(el => el.classList.remove('active'));
}

async function deleteDialog(dialogId) {
    const token = localStorage.getItem('token'); if (!token) return;
    try {
        const response = await fetch('/api/delete_dialog', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token, dialog_id: dialogId }) });
        const data = await response.json();
        if (data.status === 'success') {
            if (currentDialogId === dialogId) { currentDialogId = null; renderEmptyChat(); }
            await loadDialogs();
        } else { showNotification(data.message, 'error'); }
    } catch (e) { }
}

window.editMessage = async function(msgId) {
    const bubble = document.getElementById('msg_' + msgId); if (!bubble) return;
    const textDiv = bubble.querySelector('div:first-child'); const oldText = textDiv.textContent;
    const newText = prompt("Редактировать сообщение:", oldText);
    if (newText && newText.trim() !== "" && newText !== oldText) {
        textDiv.textContent = newText; const token = localStorage.getItem('token');
        if (token) { try { await fetch('/edit_message', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token, msg_id: msgId, new_text: newText }) }); } catch (e) {} } 
        else { const msgObj = messageHistory.find(m => m.timestamp && m.content === oldText); if(msgObj) { msgObj.content = newText; localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory)); } }
    }
}

window.deleteMessage = async function(msgId) {
    const bubble = document.getElementById('msg_' + msgId); if (!bubble) return;
    const token = localStorage.getItem('token');
    if (token) { try { const resp = await fetch('/delete_message', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token, msg_id: msgId }) }); if (resp.ok) bubble.remove(); } catch (e) { } } 
    else { const text = bubble.querySelector('div:first-child').textContent; messageHistory = messageHistory.filter(m => m.content !== text); localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory)); bubble.remove(); }
    if (!document.querySelector('#chatMessages .message')) renderEmptyChat();
}

function addMessage(role, content, skipHistory = false, msgId = null) {
    const displayContent = (role === 'assistant') ? cleanSpeechMarkers(content).trim() : content;
    if (role === 'assistant' && !displayContent) return;

    const chatMessages = document.getElementById('chatMessages');
    const emptyChat = chatMessages.querySelector('.empty-chat');
    if (emptyChat) emptyChat.remove();
    const messageElement = document.createElement('div');
    messageElement.classList.add('message', role === 'user' ? 'user-message' : 'bot-message');
    const rawMsgId = msgId || (Date.now().toString() + Math.floor(Math.random() * 1000).toString());
    const safeId = String(rawMsgId).replace(/[^a-zA-Z0-9_-]/g, '');

    if (displayContent === '🎤 [Слушаю...]') { pendingBubbleId = 'msg_' + safeId; messageElement.id = pendingBubbleId; }
    else messageElement.id = 'msg_' + safeId;

    const timeString = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    function escapeHtml(text) { return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#039;"); }

    let actionsHtml = (!displayContent.includes('🎤') && !displayContent.includes('⏳')) ? `<div class="message-actions"><button onclick="editMessage('${safeId}')" title="Редактировать"><i class="fas fa-pencil-alt"></i></button><button onclick="deleteMessage('${safeId}')" title="Удалить"><i class="fas fa-trash"></i></button></div>` : '';
    messageElement.innerHTML = `<div>${escapeHtml(displayContent)}</div><div class="message-time">${timeString}</div>${actionsHtml}`;
    chatMessages.appendChild(messageElement); chatMessages.scrollTop = chatMessages.scrollHeight;

    if (!localStorage.getItem('token') && !skipHistory && role === 'user' && !displayContent.includes('🎤') && !displayContent.includes('⏳')) {
        messageHistory.push({ role: role, content: displayContent, timestamp: new Date().toISOString() });
        localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory));
    } else if (!localStorage.getItem('token') && !skipHistory && role === 'assistant') {
        messageHistory.push({ role: role, content: displayContent, timestamp: new Date().toISOString() });
        localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory));
    }
}

function updatePendingBubble(text) {
    if (!pendingBubbleId) return;
    const b = document.getElementById(pendingBubbleId);
    if (b) {
        b.querySelector('div:first-child').textContent = text;
        if (!text.includes('⏳') && !text.includes('🎤') && !text.includes('Аудиосообщение') && !localStorage.getItem('token')) {
            messageHistory.push({ role: 'user', content: text, timestamp: new Date().toISOString() });
            localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory));
        }
    }
}
function removePendingBubble() { if (pendingBubbleId) { const b = document.getElementById(pendingBubbleId); if (b) b.remove(); pendingBubbleId = null; } }

function handleIncomingStreamData(data) {
    if (data.type === 'dialog_created') { 
        if (currentDialogId === null) currentDialogId = data.dialog_id; 
        loadDialogs(); 
    }
    if (data.type === 'dialog_deleted') {
        if (currentDialogId && String(currentDialogId) === String(data.dialog_id)) {
            currentDialogId = null;
            renderEmptyChat();
        }
        loadDialogs();
    }
    if (data.type === 'dialog_renamed') { 
        const chatSpan = document.querySelector(`.dialog-item[data-id="${data.dialog_id}"] span`); 
        if (chatSpan) chatSpan.textContent = data.name; 
    }

    if (data.type === 'msg_id_map') {
        const userBubble = document.getElementById('msg_' + data.ui_msg_id);
        if (userBubble) {
            userBubble.id = 'msg_' + data.user_msg_id;
            if (pendingBubbleId === 'msg_' + data.ui_msg_id) pendingBubbleId = 'msg_' + data.user_msg_id;
            const editBtn = userBubble.querySelector('button[title="Редактировать"]'); const delBtn = userBubble.querySelector('button[title="Удалить"]');
            if (editBtn) editBtn.setAttribute('onclick', `editMessage('${data.user_msg_id}')`);
            if (delBtn) delBtn.setAttribute('onclick', `deleteMessage('${data.user_msg_id}')`);
        }
    }

    if (data.type === 'user_transcription') {
        const bubble = (pendingBubbleId ? document.getElementById(pendingBubbleId) : null) || 
                       (data.ui_msg_id ? document.getElementById('msg_' + data.ui_msg_id) : null);
        if (bubble) {
            let firstDiv = bubble.querySelector('div:first-child');
            if (firstDiv) firstDiv.textContent = data.text;
            const actualId = bubble.id.replace('msg_', '');
            if (!bubble.querySelector('.message-actions') && !data.text.includes('🎤') && !data.text.includes('⏳')) {
                bubble.insertAdjacentHTML('beforeend', `<div class="message-actions"><button onclick="editMessage('${actualId}')" title="Редактировать"><i class="fas fa-pencil-alt"></i></button><button onclick="deleteMessage('${actualId}')" title="Удалить"><i class="fas fa-trash"></i></button></div>`);
            }
        }
    }
    
    if (data.actions && Array.isArray(data.actions)) {
        data.actions.forEach(action => {
            if (action.action_type === 'очистка истории') { ignoredMessageId = data.message_id || data.ui_msg_id; clearHistory(); }
            if (action.action_type === 'выключить микрофон') { if (isMicrophoneActive) { document.getElementById('microphone-btn').click(); showNotification("Микрофон выключен", "info"); } }
            if (action.action_type === 'смена голоса') {
                const select = document.getElementById('voice-type');
                for (let i = 0; i < select.options.length; i++) { if (select.options[i].value.toLowerCase() === String(action.action_value).toLowerCase()) { select.selectedIndex = i; localStorage.setItem('voiceType', document.getElementById('voice-type').value); break; } }
            }
        });
    }

    if (data.type === 'new_message') {
        if (data.dialog_id && currentDialogId && String(data.dialog_id) !== String(currentDialogId)) {
            return;
        }
        if (data.dialog_id && currentDialogId === null) {
            currentDialogId = data.dialog_id;
            loadDialogs();
        }

        const msgId = data.message_id || data.ui_msg_id;
        const isFinal = !data.text && (!data.actions || data.actions.length === 0);

        if (isFinal) {
            vadState = 'idle';
            pendingBubbleId = null;
            if (!window.streamAudioContext || window.streamAudioContext.currentTime >= window.nextPlayTime) {
                isPlaying = false;
            }
        }

        if (data.text && msgId !== ignoredMessageId) {
            const bubbleId = msgId ? 'msg_' + msgId : null;
            let existingBubble = bubbleId ? document.getElementById(bubbleId) : null;
            if (!existingBubble && data.sender === 'Вы' && pendingBubbleId) {
                existingBubble = document.getElementById(pendingBubbleId);
                if (existingBubble && msgId) {
                    existingBubble.id = 'msg_' + msgId;
                }
            }
            if (existingBubble) {
                let firstDiv = existingBubble.querySelector('div:first-child');
                let currentText = firstDiv.textContent;
                if (data.sender === 'Вы' || currentText.includes('[Аудиосообщение]') || currentText.includes('⏳') || currentText.includes('🎤')) {
                    firstDiv.textContent = (data.sender === 'Вы') ? data.text : cleanSpeechMarkers(data.text).trim();
                } else {
                    firstDiv.textContent = cleanSpeechMarkers(currentText + data.text);
                }
                document.getElementById('chatMessages').scrollTop = document.getElementById('chatMessages').scrollHeight;
                if (!localStorage.getItem('token') && messageHistory.length > 0 && messageHistory[messageHistory.length - 1].role === 'assistant') {
                    messageHistory[messageHistory.length - 1].content = firstDiv.textContent;
                    localStorage.setItem('guestMessageHistory', JSON.stringify(messageHistory));
                }
            } else {
                const role = (data.sender === 'Вы') ? 'user' : 'assistant';
                const textToAdd = (role === 'assistant') ? cleanSpeechMarkers(data.text).trim() : data.text;
                if (textToAdd) addMessage(role, textToAdd, false, msgId);
            }
        }
    }

    if (data.type === 'message_edited') {
        const b = document.getElementById('msg_' + data.message_id);
        if (b) {
            const textDiv = b.querySelector('div:first-child');
            if (textDiv) textDiv.textContent = data.text;
        }
    }

    if (data.type === 'delete_message') {
        if (data.message_id) {
            const b = document.getElementById('msg_' + data.message_id);
            if (b) b.remove();
            if (!document.querySelector('#chatMessages .message')) renderEmptyChat();
        }
        removePendingBubble();
        isPlaying = false; 
        vadState = 'idle';
    }

    if (data.type === 'audio_chunk') playPCM24kHz(data.audio_base64);
    if (data.type === 'notification') showNotification(data.message, data.level || 'info');
    if (data.type === 'action_result') {
        if (!data.dialog_id || !currentDialogId || String(data.dialog_id) === String(currentDialogId)) {
            addMessage('assistant', data.text, false, 'res_' + data.command_id);
        }
        showNotification(data.text, data.status === 'success' ? 'success' : 'error');
    }
}

document.getElementById('clear-history').addEventListener('click', clearHistory);
async function clearHistory(){
    renderEmptyChat();
    const token = localStorage.getItem('token');
    if (token) {
        try { 
            const r = await fetch('/clear_history', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: token, dialog_id: currentDialogId }) }); 
            const d = await r.json(); showNotification(d.message, d.status); 
        } catch (e) { showNotification('Ошибка', 'error'); }
    } else { messageHistory = []; localStorage.removeItem('guestMessageHistory'); showNotification('История очищена', 'info'); }
}
