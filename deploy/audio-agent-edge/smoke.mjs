const targets = [
  ['audio', 'http://127.0.0.1:8091/api/health'],
  ['audio-input', 'http://127.0.0.1:8093/api/health'],
  ['vision', 'http://127.0.0.1:8092/api/health'],
  ['dashboard', 'http://127.0.0.1:8080/api/health'],
  ['model-api-tls', 'https://dashscope.aliyuncs.com/'],
]

console.log(`node=${process.version} platform=${process.platform} arch=${process.arch}`)

let failures = 0
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, {
      method: 'GET',
      signal: AbortSignal.timeout(5000),
    })
    const reachable = name === 'model-api-tls' || response.ok
    console.log(`${name}: ${reachable ? 'reachable' : 'unhealthy'} (HTTP ${response.status})`)
    if (!reachable) failures += 1
  } catch (error) {
    console.log(`${name}: unreachable (${error.message}; ${error.cause?.message ?? 'no cause'})`)
    failures += 1
  }
}

process.exitCode = failures ? 1 : 0
