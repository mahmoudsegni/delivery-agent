import type { Tone } from '../ui/Badge';
import type { StreamStatus } from '../types';

/** Badge tone for a stream / sprint health status. Shared by the portfolio,
 *  stream, roadmap and command-center tiles so one status reads one way. */
export const STATUS_TONE: Record<StreamStatus, Tone> = {
  'On track': 'success',
  Ahead: 'blue',
  'At risk': 'orange',
  Behind: 'danger',
  'No data': 'neutral',
};
