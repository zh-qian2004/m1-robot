import { parentPort, workerData } from 'node:worker_threads'
import { createSherpaWakeWordDetector } from './sherpa-detector.mjs'

let detector = null
let generation = 0

createSherpaWakeWordDetector(workerData)
  .then(value => {
    detector = value
    parentPort.postMessage({ type: 'ready' })
  })
  .catch(error => parentPort.postMessage({
    type: 'error',
    message: error?.message || String(error),
  }))

parentPort.on('message', message => {
  if (message?.type === 'reset') {
    generation = message.generation
    detector?.reset()
    parentPort.postMessage({ type: 'reset.done' })
    return
  }
  if (!detector || message?.type !== 'audio') return
  try {
    if (detector.accept(message.audio, message.sampleRate)) {
      parentPort.postMessage({ type: 'detected', generation })
    }
  } catch (error) {
    parentPort.postMessage({
      type: 'error',
      message: error?.message || String(error),
    })
  } finally {
    parentPort.postMessage({ type: 'processed' })
  }
})
