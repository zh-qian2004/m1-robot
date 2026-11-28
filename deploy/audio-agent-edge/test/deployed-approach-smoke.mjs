import { pathToFileURL } from 'node:url'

const sourceDirectory = process.argv[2]
const baseUrl = process.argv[3] || 'http://127.0.0.1:8080'
if (!sourceDirectory) {
  throw new Error('usage: node deployed-approach-smoke.mjs <m1-source-directory> [dashboard-url]')
}

const moduleUrl = filename => new URL(filename, pathToFileURL(`${sourceDirectory.replace(/\/$/, '')}/`))
const { DashboardClient } = await import(moduleUrl('dashboard-client.mjs'))
const { M1RobotTools } = await import(moduleUrl('robot-tools.mjs'))
const robotTools = new M1RobotTools({
  dashboard: new DashboardClient({ baseUrl }),
})

try {
  await robotTools.initialize()
  const definition = robotTools.definitions().find(item => item.name === 'm1_approach_caller')
  if (!definition) throw new Error('m1_approach_caller is not registered')
  const result = await robotTools.handle({
    name: 'm1_approach_caller',
    arguments: { reason: 'deployment smoke' },
  })
  console.log(JSON.stringify({
    tool: definition.name,
    description: definition.description,
    result,
  }))
} finally {
  robotTools.closeApproachObservation?.()
}
