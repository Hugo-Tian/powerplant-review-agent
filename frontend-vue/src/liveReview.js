// One POST, one execution. Never retry on a truncated response.
export async function streamReview(id, mode, onEvent) {
  const abort = new AbortController()
  const timeout = setTimeout(() => abort.abort(), 300000)
  const interrupted = '审核连接中断，请刷新列表核对进度，避免重复提交。'
  try {
    const response = await fetch('/api/orders/' + encodeURIComponent(id) + '/multi-agent-review?stream=true', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode }),
      signal: abort.signal,
    })
    if (!response.ok || !response.body) throw new Error('无法开始审核（' + response.status + '），请核对工单。')
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
    let buffer = ''
    while (true) {
      const { done, value } = await reader.read()
      if (done) throw new Error(interrupted)
      const lines = (buffer + value).split('\n')
      buffer = lines.pop()
      for (const line of lines) {
        if (!line.trim()) continue
        const event = JSON.parse(line)
        if (event.kind === 'error') throw new Error(event.message)
        if (event.kind === 'result') return event.result
        onEvent(event)
      }
    }
  } catch (err) {
    if (err.name === 'AbortError' || err instanceof TypeError || err instanceof SyntaxError) throw new Error(interrupted)
    throw err
  } finally {
    clearTimeout(timeout)
  }
}
