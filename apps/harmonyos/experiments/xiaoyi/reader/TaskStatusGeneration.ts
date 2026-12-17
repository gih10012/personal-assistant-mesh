// Process-local witness only. Restarting or entering another process fails closed.
export class TaskStatusGeneration {
  private current: object | undefined = undefined;
  private witnessed: string | undefined = undefined;

  begin(): object {
    const generation: object = {};
    this.current = generation;
    this.witnessed = undefined;
    return generation;
  }

  isCurrent(generation: object): boolean {
    return this.current === generation;
  }

  confirm(generation: object, aggregate: string): void {
    if (this.isCurrent(generation) && aggregate !== '') this.witnessed = aggregate;
  }

  readable(aggregate: string): string {
    return this.witnessed === aggregate ? aggregate : '';
  }
}

export const taskStatusGeneration = new TaskStatusGeneration();
