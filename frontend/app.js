const apiBase = window.deepAgentApiBase || 'http://127.0.0.1:8000'
const $ = id => document.getElementById(id)
const mobile = () => innerWidth <= 850
const historyKey = 'orbit.history.v1'
const labels = {queued:'等待执行', running:'调研中', waiting_review:'待确认', stopping:'停止中', stopped:'已停止', failed:'执行失败'}
const pendingStatuses = ['queued','running','stopping','waiting_review']
const analysisStates = new Map()
const analysisLabels = {
  pending:'等待执行', running:'分析中', stopping:'停止中', cancelled:'已停止',
  success:'已完成', partial:'部分完成', error:'分析失败'
}
let sessions = []
let active = null
let deleting = null
let legacy = []
try {
  legacy = JSON.parse(localStorage.getItem(historyKey) || '[]')
} catch {
  legacy = []
}

function element(tag, text, parent, cls='') {
  const el = document.createElement(tag)
  el.textContent = text
  el.className = cls
  parent.append(el)
  return el
}

async function request(path, options) {
  const response = await fetch(apiBase + path, options)
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(error.detail || '请求失败，请稍后重试')
  }
  return response
}

function renderList() {
  const list = $('list')
  const query = $('filter').value.trim().toLowerCase()
  list.replaceChildren()
  for (const s of sessions) {
    if (!s.title.toLowerCase().includes(query)) continue
    const row = element('div', '', list, s === active ? 'row selected' : 'row')
    const button = element('button', '', row)
    element('span', s.title, button)
    button.title = s.title
    const date = new Date(s.updated_at).toLocaleDateString('zh-CN', {month:'short',day:'numeric'})
    element('small', labels[s.status] || date, button)
    button.onclick = () => select(s)
    const remove = element('button', '×', row, 'delete')
    remove.title = '删除会话'
    remove.setAttribute('aria-label', '删除会话 ' + s.title)
    remove.onclick = () => confirmDelete(s)
  }
  if (!list.children.length) element('p', query ? '没有匹配的会话' : '暂无会话', list)
}

function showAnalysis(box, task) {
  box.replaceChildren()
  const header = element('div', '', box, 'analysis-header')
  element('strong', '后台分析', header)
  element('span', analysisLabels[task.status] || '查询中', header, 'analysis-status')
  if (['pending','running'].includes(task.status)) {
    const stop = element('button', '停止分析', header)
    stop.onclick = async () => {
      stop.disabled = true
      try {
        await request(task.path + '/stop', {method:'POST'})
        task.status = 'stopping'
      } catch (error) {
        task.notice = error.message
      }
      showAnalysis(box, task)
    }
  }
  if (['pending','running','success','partial'].includes(task.status) && task.session === active && !active.busy && !active.review) {
    const add = element('button', '补充需求', header)
    add.onclick = () => {
      const prompt = $('prompt')
      const prefix = '补充后台分析任务 ' + task.id + '：'
      if (!prompt.value.startsWith(prefix)) prompt.value = prefix + prompt.value
      resizePrompt()
      prompt.focus()
    }
  }
  if (task.notice) element('p', task.notice, box)
  if (task.summary && task.summary.includes('DSML｜｜')) {
    const details = element('details', '', box, 'analysis-details')
    element('summary', '分析未返回文字结论，查看原始输出', details)
    element('pre', task.summary, details)
  } else if (task.summary) {
    renderReply(box, task.summary)
  }
  for (const error of task.errors || []) element('p', error, box)
  renderFiles(box, task.artifacts || [])
}

async function pollAnalysis(task) {
  if (analysisStates.get(task.id) !== task) return
  if (!sessions.includes(task.session)) {
    analysisStates.delete(task.id)
    return
  }
  try {
    const data = await (await request(task.path)).json()
    Object.assign(task, data, {notice:''})
  } catch (error) {
    task.notice = error.message
    task.status = 'pending'
  }
  if (analysisStates.get(task.id) !== task) return
  const box = document.getElementById('analysis-' + task.id)
  if (box) showAnalysis(box, task)
  if (['pending','running','stopping'].includes(task.status)) {
    setTimeout(() => pollAnalysis(task), task.notice ? 5000 : 2000)
  }
}

function renderAnalysis(session, id, parent) {
  let task = analysisStates.get(id)
  if (!task) {
    task = {id, session, path:'/threads/' + session.thread + '/analysis/' + id}
    analysisStates.set(id, task)
    pollAnalysis(task)
  }
  const box = element('article', '', parent, 'analysis-card')
  box.id = 'analysis-' + id
  showAnalysis(box, task)
}

function renderFollowups() {
  const box = $('followups')
  box.replaceChildren()
  box.hidden = !active?.waiting?.length
  for (const turn of active?.waiting || []) {
    const row = element('div', '', box, 'followup')
    element('small', '已排队', row)
    element('span', turn.question, row).title = turn.question
    const cancel = element('button', '撤回', row)
    const session = active
    const promote = element('button', '立即执行', row, 'promote')
    promote.title = '中断当前任务并执行这条消息'
    promote.disabled = cancel.disabled = !!(session.sending || session.loading || session.promoting)
    promote.onclick = () => {
      session.waiting = session.waiting.filter(item => item !== turn)
      const previous = session.turns.at(-1)
      if (previous && pendingStatuses.includes(session.status)) {
        previous.status = 'stopped'
        previous.notice = '已中断'
      }
      session.turns.push({...turn, reply:''})
      stream(session, null, true)
      followEnd()
    }
    cancel.onclick = async () => {
      cancel.disabled = true
      try {
        const path = '/threads/' + session.thread + '/runs/' + turn.run_id + '/stop'
        const data = await (await request(path, {method:'POST'})).json()
        if (data.status === 'stopped') session.waiting = session.waiting.filter(item => item !== turn)
        if (!session.busy) await loadThread(session)
      } catch (error) {
        session.error = error.message
      } finally {
        if (session === active) render()
      }
    }
  }
}

function render() {
  renderList()
  $('home').hidden = $('examples').hidden = !!active
  $('chat').hidden = $('more').hidden = !active
  $('title').textContent = active?.title || '新建会话'
  const pending = pendingStatuses.includes(active?.status)
  const stopping = active?.status === 'stopping' || active?.stopPending
  const queueing = pending || active?.busy || active?.waiting?.length
  $('send').classList.toggle('queued', !!queueing)
  $('send').textContent = queueing ? '排队发送' : '↑'
  $('send').setAttribute('aria-label', queueing ? '排队发送' : '发送消息')
  $('send').disabled = !!(stopping || active?.sending || active?.loading || (active?.busy && !active.turns.at(-1)?.run_id))
  $('prompt').placeholder = queueing ? '补充需求，当前任务结束后自动执行…' : '描述你的调研需求…'
  renderFollowups()
  $('stop').hidden = !pending
  $('stop').disabled = !!(stopping || !active?.turns?.at(-1)?.run_id || active?.loading)
  $('stop').lastChild.textContent = stopping ? '停止中…' : '停止任务'
  const chat = $('chat')
  const positions = new Map(Array.from(chat.querySelectorAll('.table-scroll'), el => [el.dataset.key, el.scrollLeft]))
  chat.replaceChildren()
  if (!active) return
  if (active.loading) element('p', '正在读取会话…', chat)
  if (active.error) element('p', active.error, chat)
  const latestTasks = new Map()
  for (const turn of active.turns || []) {
    for (const id of turn.analysis_tasks || []) latestTasks.set(id, turn)
  }
  for (const turn of active.turns || []) {
    element('article', turn.question, chat, 'user')
    const box = element('article', '', chat)
    if (turn.todos?.length) {
      const details = element('details', '', box)
      details.open = turn === active.turns.at(-1) && active.status !== 'completed'
      const done = turn.todos.filter(t => t.status === 'completed').length
      element('summary', '调研进度  ' + done + ' / ' + turn.todos.length, details)
      const steps = element('ol', '', details)
      for (const todo of turn.todos) {
        const icon = {completed:'✓', in_progress:'●', pending:'○'}[todo.status] || '○'
        element('li', icon + ' ' + todo.content, steps)
      }
    }
    if (turn.reply) {
      const complete = turn.status === 'completed' || (!active.busy && !pending)
      if (complete) {
        const files = turn.reply.matchAll(/(?:\/workspace\/|[\\/]download[\\/])([^\n`<>]*?\.(?:md|csv|png|xlsx|pptx|pdf))\b/gi)
        renderFiles(box, Array.from(files, match => match[1]))
      }
      renderReply(box, turn.reply)
      if (complete) {
        const tools = element('div', '', box, 'reply-tools')
        const copy = element('button', '复制回复', tools)
        copy.onclick = () => copyText(copy, turn.reply)
      }
    }
    if (turn.notice) element('p', turn.notice, box)
    for (const id of turn.analysis_tasks || []) {
      if (latestTasks.get(id) === turn) renderAnalysis(active, id, chat)
    }
  }
  for (const el of chat.querySelectorAll('.table-scroll')) {
    el.scrollLeft = positions.get(el.dataset.key) || 0
  }
  if (active.review && !active.stopPending) reviewForm(active)
}

function reviewForm(s) {
  const box = element('article', '', $('chat'), 'plan')
  element('strong', '确认调研计划', box)
  const action = s.review.review.action_requests[0]
  const fields = action.args.todos.map((todo, index) => {
    const input = element('input', '', box)
    input.value = s.reviewDraft?.[index] ?? todo.content
    input.oninput = () => {
      s.reviewDraft ??= []
      s.reviewDraft[index] = input.value
    }
    input.setAttribute('aria-label', '计划步骤 ' + (index + 1))
    return input
  })
  const approve = element('button', '确认执行', box, 'primary')
  approve.onclick = () => {
    const todos = action.args.todos.map((todo,i) => ({...todo,content:fields[i].value.trim()}))
    if (todos.some(t => !t.content)) return alert('请填写每项计划')
    const edited = todos.some((t,i) => t.content !== action.args.todos[i].content)
    stream(s, edited ? {type:'edit',edited_action:{name:action.name,args:{todos}}} : {type:'approve'})
  }
  element('button', '拒绝计划', box).onclick = () => stream(s,{type:'reject',message:'取消当前计划，停止执行。'})
}

function followEnd() {
  $('scroll').scrollTop = $('scroll').scrollHeight
}

async function loadThread(s) {
  if (s.busy || s.loading) return
  s.loading = true
  s.error = ''
  try {
    const data = await (await request('/threads/' + s.thread)).json()
    const cached = legacy.find(item => item.thread === s.thread)
    for (const turn of data.turns) {
      if (turn.status === 'completed' && !turn.reply) {
        turn.reply = cached?.turns.find(t => t.question === turn.question)?.reply || ''
        if (!turn.reply) turn.notice = '此历史会话仅保留了请求记录。'
      } else if (turn.status !== 'completed') {
        turn.notice = turn.notice || labels[turn.status] || ''
      }
    }
    const head = data.turns.find(turn => turn.status !== 'stopping' && pendingStatuses.includes(turn.status))
      || data.turns.find(turn => turn.status === 'stopping')
    s.waiting = data.turns.filter(turn => turn !== head && turn.status === 'queued')
    s.turns = data.turns.filter(turn => !s.waiting.includes(turn))
    if (data.review?.interrupt_id !== s.review?.interrupt_id) s.reviewDraft = null
    s.review = data.review
    s.status = head?.status || s.turns.at(-1).status
    if (s.status === 'waiting_review' && !s.review) s.error = '该历史计划无法恢复，请新建会话。'
  } catch (error) {
    s.error = error.message
  } finally {
    s.loading = false
    if (s === active) {
      render()
      followEnd()
    }
  }
}

function select(s) {
  if (active) active.draft = $('prompt').value
  active = s
  $('prompt').value = s?.draft || ''
  resizePrompt()
  if (mobile()) document.body.classList.add('closed')
  if (s && !s.busy && !s.review) loadThread(s)
  render()
  followEnd()
  if (!s) $('prompt').focus()
}

function confirmDelete(s) {
  deleting = s
  $('target').textContent = s.title
  $('error').textContent = ''
  $('remove').disabled = s.busy || ['running','queued','stopping'].includes(s.status)
  if ($('remove').disabled) $('error').textContent = '请等待任务结束后再删除。'
  $('confirm').showModal()
}

$('cancel').onclick = () => $('confirm').close()
$('confirm').oncancel = e => {
  if ($('cancel').disabled) e.preventDefault()
}
$('remove').onclick = async () => {
  const s = deleting
  $('cancel').disabled = $('remove').disabled = true
  try {
    await request('/threads/' + s.thread, {method:'DELETE',headers:{'X-Confirm-Thread':s.thread}})
    sessions = sessions.filter(item => item !== s)
    for (const [id, task] of analysisStates) {
      if (task.session === s) analysisStates.delete(id)
    }
    legacy = legacy.filter(item => item.thread !== s.thread)
    try {
      localStorage.setItem(historyKey, JSON.stringify(legacy))
    } catch {
      console.warn('无法更新旧版浏览器缓存')
    }
    $('confirm').close()
    if (active === s) select(null)
    else renderList()
  } catch (error) {
    $('error').textContent = error.message
  } finally {
    $('cancel').disabled = $('remove').disabled = false
  }
}

function markStopped(s, turn) {
  s.status = 'stopped'
  s.waiting = []
  s.review = null
  turn.status = 'stopped'
  turn.notice = '已停止'
  turn.reply = ''
  turn.todos = []
}

$('stop').onclick = async () => {
  const s = active
  const turn = s.turns.at(-1)
  if (s.stopPending || !turn?.run_id) return
  s.stopPending = true
  s.error = ''
  render()
  try {
    const path = '/threads/' + s.thread + '/runs/' + turn.run_id + '/stop'
    const data = await (await request(path, {method:'POST'})).json()
    if (s.turns.at(-1) !== turn || s.status === 'stopped') return
    if (data.status === 'stopped') markStopped(s, turn)
    else if (s.status !== 'completed') {
      s.status = 'stopping'
      turn.notice = '正在停止任务…'
    }
  } catch (error) {
    s.error = error.message
    if (!s.busy) await loadThread(s)
  } finally {
    s.stopPending = false
    if (s === active) render()
    else renderList()
  }
}

async function stream(s, decision, interrupt = false) {
  // 旧流可能晚于新任务返回 stopped，不能让它覆盖新一轮的状态。
  s.controller?.abort()
  const controller = new AbortController()
  s.controller = controller
  const turn = s.turns.at(-1)
  const review = s.review
  s.busy = true
  s.promoting = interrupt
  s.reviewDraft = null
  s.error = ''
  s.review = null
  s.status = 'queued'
  turn.notice = '正在提交…'
  render()
  let accepted = false
  try {
    const url = decision ? '/threads/' + s.thread + '/review/stream'
      : interrupt ? '/threads/' + s.thread + '/runs/' + turn.run_id + '/interrupt/stream' : '/chat/stream'
    const body = decision ? {decision,interrupt_id:review.interrupt_id,run_id:review.run_id}
      : interrupt ? {} : {message:turn.question,thread_id:s.thread}
    const response = await request(url, {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal:controller.signal
    })
    accepted = true
      s.promoting = false
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
    let buffer = '', finished = false
    while (true) {
      const {done,value} = await reader.read()
      if (done || controller.signal.aborted) break
      buffer += value
      const frames = buffer.split(/\r?\n\r?\n/)
      buffer = frames.pop()
      for (const frame of frames) {
        const event = frame.match(/^event: (.+)$/m)?.[1]
        const data = frame.match(/^data: (.+)$/m)?.[1]
        if (!data) continue
        const item = JSON.parse(data)
        if (event === 'queued') {
          turn.run_id = item.run_id
          turn.notice = interrupt ? '正在切换任务…' : '等待执行…'
        }
        if (event === 'stopped') {
          markStopped(s, turn)
          finished = true
          continue
        }
        if (s.status === 'stopped' || s.status === 'stopping') continue
        if (event === 'analysis_task') {
          turn.analysis_tasks = [...new Set([...(turn.analysis_tasks || []), item.task_id])]
          analysisStates.delete(item.task_id)
        }
        if (event === 'running') {
          s.status = 'running'
          turn.notice = '正在执行…'
        }
        if (event === 'todo_delta' || event === 'text_delta') {
          s.status = 'running'
          turn.notice = ''
          if (event === 'todo_delta') turn.todos = item.todos
          else turn.reply += item.text
        }
        if (event === 'waiting_review' || event === 'done') {
          s.status = item.status
          if (event === 'waiting_review') s.review = item
          else turn.reply = item.reply
          turn.notice = ''
          finished = true
        }
        if (event === 'error') throw new Error(item.message)
      }
      if (active === s) {
        const scroll = $('scroll')
        const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 120
        render()
        if (follow || s.review) followEnd()
      }
    }
    if (!finished) throw new Error('连接中断，请重新打开会话查看状态')
  } catch (error) {
    if (controller.signal.aborted) return
    turn.notice = error.message
    s.status = 'failed'
    if (!accepted && !interrupt && !review && active === s) {
      $('prompt').value = turn.question
      resizePrompt()
    }
    if (!accepted && review) {
      s.review = review
      s.status = 'waiting_review'
    }
  } finally {
    if (s.controller !== controller) return
    s.controller = null
    s.promoting = false
    s.busy = false
    if ((interrupt && !accepted) || (s.waiting?.length && !s.review)) await loadThread(s)
    if (active === s) render()
    else renderList()
  }
}

function resizePrompt() {
  const prompt = $('prompt')
  prompt.style.height = 'auto'
  prompt.style.height = prompt.scrollHeight + 'px'
}
$('prompt').oninput = resizePrompt
async function enqueueFollowup(s, message) {
  s.sending = true
  s.error = ''
  render()
  try {
    const response = await request('/threads/' + s.thread + '/followups', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({message})
    })
    const turn = await response.json()
    s.waiting = [...(s.waiting || []), turn]
    if (!s.busy && !s.review) await loadThread(s)
  } catch (error) {
    s.error = error.message
    if (s === active && !$('prompt').value) {
      $('prompt').value = message
      resizePrompt()
    }
  } finally {
    s.sending = false
    if (s === active) render()
  }
}

$('composer').onsubmit = e => {
  e.preventDefault()
  const text = $('prompt').value.trim()
  if (!text || $('send').disabled || active?.loading) return
  if (!active) {
    active = {thread:crypto.randomUUID().replaceAll('-',''),title:text.slice(0,60),turns:[]}
  }
  active.updated_at = new Date()
  sessions = [active, ...sessions.filter(s => s !== active)]
  const format = $('format').value
  const message = text + (format === '分析报告' ? '' : '\n交付格式：' + format)
  $('prompt').value = ''
  resizePrompt()
  if (active.busy || pendingStatuses.includes(active.status) || active.waiting?.length) {
    enqueueFollowup(active, message)
    return
  }
  active.turns.push({question:message,reply:''})
  stream(active)
  followEnd()
}
$('prompt').onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    $('composer').requestSubmit()
  }
}
document.querySelectorAll('[data-prompt]').forEach(btn => btn.onclick = () => {
  $('prompt').value = btn.dataset.prompt
  resizePrompt()
  $('prompt').focus()
})
$('menu').onclick = () => document.body.classList.toggle('closed')
$('collapse').onclick = $('shade').onclick = () => document.body.classList.add('closed')
$('fresh').onclick = () => select(null)
$('more').onclick = () => confirmDelete(active)
$('filter').oninput = renderList
document.addEventListener('keydown', e => {
  if ($('confirm').open || !e.ctrlKey) return
  if (e.key === 'k' || e.key === 'n') {
    e.preventDefault()
    if (e.key === 'n') select(null)
    else {
      document.body.classList.remove('closed')
      $('filter').focus()
    }
  }
})

async function refreshSessions() {
  try {
    const rows = await (await request('/threads')).json()
    const wasPending = pendingStatuses.includes(active?.status)
    const previous = new Map(sessions.map(s => [s.thread,s]))
    const loaded = rows.map(row => {
      const s = previous.get(row.thread)
      if (!s) return {...row,title:row.title || '历史会话'}
      if (!s.busy) Object.assign(s, row, {title: row.title || '历史会话'})
      return s
    })
    sessions = [...sessions.filter(s => s.busy && !loaded.includes(s)), ...loaded]
    $('health').textContent = '已连接'
    $('health').classList.add('online')
    renderList()
    if (active && !sessions.includes(active) && !active.busy && !active.loading) {
      select(null)
    } else if (active && !active.busy && !active.stopPending && wasPending && !active.review) {
      loadThread(active)
    }
  } catch {
    $('health').textContent = '服务离线'
    $('health').classList.remove('online')
  }
}
if (!mobile()) document.body.classList.remove('closed')
render()
refreshSessions()
setInterval(refreshSessions, 10000)
setInterval(() => {
  if (active && !active.busy && !active.review && !active.stopPending &&
      (active.waiting?.length || ['queued','running','stopping'].includes(active.status))) {
    loadThread(active)
  }
}, 2000)
