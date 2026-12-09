@export()
@sealed()
type Inference = {
  mode: 'foundry' | 'claude'
  @minLength(1)
  triageDeployment: string
  escalationDeployment: string
}
