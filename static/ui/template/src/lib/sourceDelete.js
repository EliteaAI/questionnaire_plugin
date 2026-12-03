// The delete call of a source and the warning that a refusal opens. Plain functions, so node can check them.

// The first call carries no list. A confirm names the configs the warning showed: the server refuses it again
// when a config that is not in the list uses the source by then.
export function deleteSourcePath(id, configs) {
  if (!configs || configs.length === 0) return `/sources/${id}`
  return `/sources/${id}?confirm=true&configs=${configs.map(config => config.config_id).join(',')}`
}

// Only the current version of a config counts, and each config gets a new version when the admin confirms.
export function deleteWarningText(refusal) {
  const names = refusal.configs.map(config => config.name).join(', ')
  return `${refusal.name} is used by the current version of ${names}. Deleting it removes the source from those configs: each one gets a new version. Earlier versions and finished runs keep it. The files and the index stay in the project.`
}
