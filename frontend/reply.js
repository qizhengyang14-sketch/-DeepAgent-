// Marked 只负责分词。所有内容通过 DOM 文本节点渲染，不执行模型返回的 HTML。
function renderReply(parent, text) {
  const reply = element('div', '', parent, 'reply')
  try {
    renderTokens(reply, marked.lexer(text, {gfm:true, breaks:true}))
  } catch {
    reply.textContent = text
    reply.classList.add('plain')
  }
  return reply
}

function renderTokens(parent, tokens) {
  for (const token of tokens) {
    const {type, text, raw} = token
    if (type === 'space') continue
    if (type === 'table') {
      renderTable(parent, token)
      continue
    }
    if (type === 'list') {
      const list = element(token.ordered ? 'ol' : 'ul', '', parent)
      if (token.ordered) list.start = token.start
      for (const item of token.items) renderTokens(element('li', '', list), item.tokens)
      continue
    }
    if (type === 'code') {
      const pre = element('pre', '', parent)
      element('code', text, pre)
      continue
    }
    if (type === 'link') {
      let url
      try { url = new URL(token.href) } catch {}
      if (url && ['https:', 'http:'].includes(url.protocol)) {
        const link = element('a', '', parent)
        link.href = url.href
        link.target = '_blank'
        link.rel = 'noopener noreferrer'
        renderTokens(link, token.tokens)
      } else {
        parent.append(text)
      }
      continue
    }
    if (type === 'text' && token.tokens) {
      renderTokens(parent, token.tokens)
      continue
    }
    const tag = {paragraph:'p', heading:'h' + Math.max(2, token.depth || 2),
      strong:'strong', em:'em', del:'del', codespan:'code', blockquote:'blockquote', br:'br', hr:'hr'}[type]
    if (tag) {
      const node = element(tag, '', parent)
      if (token.tokens) renderTokens(node, token.tokens)
      else if (type === 'codespan') {
        const path = text.replaceAll('\\', '/')
        if (/(?:\/workspace\/|\/download\/).+\.(?:md|csv|png|xlsx|pptx|pdf)$/i.test(path)) {
          node.title = text
          node.textContent = path.split('/').pop()
        } else {
          node.textContent = text
        }
      }
    } else {
      parent.append(type === 'text' || type === 'escape' ? text : raw)
    }
  }
}

async function copyText(button, text) {
  const before = button.textContent
  button.disabled = true
  try {
    await navigator.clipboard.writeText(text)
    button.textContent = '已复制'
  } catch {
    button.textContent = '复制失败'
  }
  setTimeout(() => {
    button.textContent = before
    button.disabled = false
  }, 1400)
}

function renderTable(parent, token) {
  const frame = element('div', '', parent, 'table-frame')
  const controls = element('div', '', frame, 'table-controls')
  const scroll = element('div', '', frame, 'table-scroll')
  scroll.dataset.key = token.raw.slice(0, 120)
  scroll.tabIndex = 0
  const table = element('table', '', scroll)
  table.style.setProperty('--columns', token.header.length)
  const header = table.createTHead().insertRow()
  for (const cell of token.header) {
    const th = element('th', '', header)
    th.scope = 'col'
    renderTokens(th, cell.tokens)
  }
  const body = table.createTBody()
  for (const cells of token.rows) {
    const row = body.insertRow()
    cells.forEach((cell, index) => {
      const td = row.insertCell()
      td.dataset.label = header.cells[index]?.textContent || ''
      renderTokens(td, cell.tokens)
    })
  }
  if (!parent.closest('#preview')) {
    const expand = element('button', '展开表格', controls)
    expand.onclick = () => openPreview('对比表', table.cloneNode(true))
  }
  const copy = element('button', '复制表格', controls)
  copy.onclick = () => copyText(copy, Array.from(table.rows, row =>
    Array.from(row.cells, cell => cell.textContent).join('\t')).join('\n'))
}

function openPreview(title, content, url = '') {
  $('previewTitle').textContent = title
  $('previewBody').replaceChildren(content)
  $('previewBody').scrollTop = 0
  const download = $('previewDownload')
  download.hidden = !url
  download.href = url
  const dialog = $('preview')
  if (!dialog.open) dialog.showModal()
}

async function previewFile(name, url) {
  if (/\.png$/i.test(name)) {
    const image = document.createElement('img')
    image.alt = name
    image.src = url
    openPreview(name, image, url)
    return
  }
  const content = document.createElement('div')
  content.textContent = '正在读取报告…'
  openPreview(name, content, url)
  try {
    const response = await fetch(url)
    if (!response.ok) throw new Error()
    const text = await response.text()
    content.replaceChildren()
    renderReply(content, text)
  } catch {
    content.textContent = '报告暂时无法预览，请尝试下载。'
  }
}

function renderFiles(parent, paths) {
  const files = new Set(paths.map(path => path.replaceAll('\\', '/').replace(/^\/workspace\//, '')))
  if (!files.size) return
  const group = element('div', '', parent, 'files')
  for (const path of files) {
    const name = path.split('/').pop()
    const url = apiBase + '/artifact?path=' + encodeURIComponent(path)
    const row = element('div', '', group, 'file-row')
    const ext = name.split('.').pop().toUpperCase()
    if (ext !== 'PNG') element('span', ext, row, 'file-type')
    const filename = element('span', name, row, 'file-name')
    filename.title = name
    if (ext === 'PNG') {
      const thumb = element('img', '', row, 'file-thumb')
      thumb.alt = ''
      thumb.loading = 'lazy'
      thumb.src = url
      thumb.onerror = () => thumb.remove()
    }
    if (['MD','PNG'].includes(ext)) {
      const preview = element('button', '预览', row)
      preview.onclick = () => previewFile(name, url)
    }
    const download = element('a', '下载', row)
    download.href = url
    download.download = name
  }
}

document.getElementById('previewClose').onclick = () => document.getElementById('preview').close()
document.getElementById('preview').addEventListener('close', () => {
  document.getElementById('previewBody').replaceChildren()
})
