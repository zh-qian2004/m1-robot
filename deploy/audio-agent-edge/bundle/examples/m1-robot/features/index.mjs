import { M1FeatureRegistry } from './registry.mjs'
import { volumeFeature } from './volume.mjs'

// Add new independent features here. Their tool definitions and handlers are
// then shared by the realtime Agent and backend MCP without editing either.
export function createM1FeatureRegistry(dependencies) {
  return new M1FeatureRegistry([
    volumeFeature(dependencies),
  ])
}
