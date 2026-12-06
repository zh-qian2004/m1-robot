// A feature owns its tool descriptions and handlers. Both the realtime client
// and backend MCP consume this registry through M1RobotTools.
export class M1FeatureRegistry {
  constructor(features) {
    this.tools = new Map()
    for (const feature of features) {
      if (!feature?.id || !Array.isArray(feature.tools)) {
        throw new TypeError('feature requires an id and tools array')
      }
      for (const { run, ...definition } of feature.tools) {
        if (!definition.name || typeof run !== 'function') {
          throw new TypeError(`feature ${feature.id} requires named tool handlers`)
        }
        if (this.tools.has(definition.name)) {
          throw new Error(`duplicate M1 tool: ${definition.name}`)
        }
        this.tools.set(definition.name, { definition, run })
      }
    }
  }

  definitions() {
    return [...this.tools.values()].map(({ definition }) => ({ ...definition }))
  }

  has(name) { return this.tools.has(name) }

  handle(name, args) {
    const entry = this.tools.get(name)
    if (!entry) throw new Error(`unknown M1 feature tool: ${name}`)
    return entry.run(args)
  }
}
