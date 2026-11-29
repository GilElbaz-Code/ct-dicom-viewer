import {
  Alert,
  Autocomplete,
  Badge,
  Button,
  FileInput,
  Group,
  Paper,
  SimpleGrid,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { usePrevious } from "@mantine/hooks";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type SubmitEvent, useEffect, useState } from "react";
import { type Job, type JobStatus, api, pagedQuery } from "../api";

const STATUS_COLOR: Record<JobStatus, string> = { queued: "gray", running: "blue", done: "teal", failed: "red" };

const active = (job: Job) => job.status === "queued" || job.status === "running";

/** Tray with an up arrow: marks the CSV picker as a file upload. */
function UploadIcon() {
  return (
    <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2" />
      <path d="M12 15V4M7 9l5-5 5 5" />
    </svg>
  );
}

/** Jobs are stored in the database, so this page shows the same list after closing and reopening the browser. */
export function Jobs({ onOpen }: { onOpen: (id: number) => void }) {
  const queryClient = useQueryClient();
  const [batchId, setBatchId] = useState<string | null>(null);
  const [path, setPath] = useState("");
  const [csv, setCsv] = useState<File | null>(null);
  // New for every picked file and kept across retries of its upload, so a resend cannot create the jobs twice.
  const [csvBatchId, setCsvBatchId] = useState("");

  const directories = useQuery({ queryKey: ["directories"], queryFn: api.directories });
  const jobs = useInfiniteQuery({
    ...pagedQuery(["jobs", batchId], (beforeId) => api.jobs(batchId, beforeId)),
    // Poll only while something is still waiting or running.
    refetchInterval: (query) => (query.state.data?.pages.flat().some(active) ? 2000 : false),
  });
  const jobList = jobs.data;
  const indexing = new Set(jobList?.filter(active).map((job) => job.path)); // folders with a job waiting or running
  // The newest finish time moves whenever a job settles, even one that finished between two polls: reload the folder
  // list then, so its "Indexed" marks are current. Not when the jobs (re)load: the folder list is current then.
  const lastFinished = jobList?.reduce((latest, job) => Math.max(latest, job.finished_at ? Date.parse(job.finished_at) : 0), 0);
  const previousFinished = usePrevious(lastFinished);
  useEffect(() => {
    if (previousFinished !== undefined && lastFinished !== undefined && lastFinished !== previousFinished) {
      void queryClient.invalidateQueries({ queryKey: ["directories"] });
    }
  }, [lastFinished, previousFinished, queryClient]);

  const refreshJobs = () => queryClient.invalidateQueries({ queryKey: ["jobs"] });
  const indexFolder = useMutation({
    mutationFn: api.indexFolder,
    onSuccess: () => {
      setBatchId(null);
      setPath("");
      refreshJobs();
    },
  });
  const indexCsv = useMutation({
    mutationFn: api.indexCsv,
    onSuccess: () => {
      setBatchId(null); // new jobs appear on top of the full history; "CSV batch" narrows to one upload
      setCsv(null);
      refreshJobs();
    },
  });
  const error = indexFolder.error ?? indexCsv.error ?? jobs.error ?? directories.error;

  function submitPath(event: SubmitEvent) {
    event.preventDefault();
    const folder = path.trim();
    if (folder) indexFolder.mutate(folder);
  }

  return (
    <Stack gap="lg">
      {error && <Alert color="red">{error.message}</Alert>}

      <SimpleGrid cols={{ base: 1, md: 2 }} spacing="lg">
        <Paper withBorder p="md">
          <Title order={2} fz="md">Index a folder</Title>
          <Text size="sm" c="dimmed" mt={4}>
            Each folder holds one DICOM series. Indexing reads the headers, saves the metadata and builds the
            sagittal view.
          </Text>
          <Stack gap={0} my="sm">
            {directories.data?.map(({ name, indexed }) => (
              <Group key={name} justify="space-between" py={6} className="folder-row">
                <Group gap="xs">
                  <Text size="sm">{name}</Text>
                  {indexed && <Badge size="sm" variant="light" color="teal" tt="none">Indexed</Badge>}
                </Group>
                {/* Re-index is a deliberate choice: it rebuilds the series, e.g. after its files changed. */}
                <Button
                  size="compact-sm"
                  variant={indexed ? "subtle" : "light"}
                  disabled={indexFolder.isPending || indexing.has(name)}
                  onClick={() => indexFolder.mutate(name)}
                >
                  {indexing.has(name) ? "Indexing…" : indexed ? "Re-index" : "Index"}
                </Button>
              </Group>
            ))}
            {directories.data?.length === 0 && (
              <Text size="sm">No folders in the data directory yet. Copy one folder per series into data/.</Text>
            )}
          </Stack>
          <form onSubmit={submitPath}>
            <Group gap="xs" align="flex-end">
              <Autocomplete
                flex={1}
                label="Or type a path inside the data directory"
                placeholder="study_1/series_2"
                data={directories.data?.map((d) => d.name) ?? []}
                value={path}
                onChange={setPath}
              />
              <Button type="submit" variant="default" loading={indexFolder.isPending}>
                Index
              </Button>
            </Group>
          </form>
        </Paper>

        <Paper withBorder p="md">
          <Title order={2} fz="md">Index from a CSV</Title>
          <Text size="sm" c="dimmed" mt={4}>
            One folder path per row, relative to the data directory. A first row reading "path" is skipped. Every row
            becomes its own job, so one bad row does not stop the others.
          </Text>
          <Group gap="xs" align="flex-end" mt="sm">
            <FileInput
              flex={1}
              label="CSV file"
              placeholder="Click to upload a .csv file"
              leftSection={<UploadIcon />}
              accept=".csv,text/csv"
              clearable
              value={csv}
              onChange={(file) => {
                setCsv(file);
                setCsvBatchId(crypto.randomUUID());
              }}
            />
            <Button
              disabled={!csv}
              loading={indexCsv.isPending}
              onClick={() => csv && indexCsv.mutate({ file: csv, batchId: csvBatchId })}
            >
              Index all rows
            </Button>
          </Group>
        </Paper>
      </SimpleGrid>

      <Paper withBorder p="md">
        <Group justify="space-between" mb="sm">
          <Title order={2} fz="md">Jobs</Title>
          {batchId && (
            <Group gap="xs">
              <Text size="sm" c="dimmed">Showing CSV batch {batchId.slice(0, 8)}</Text>
              <Button size="compact-sm" variant="light" onClick={() => setBatchId(null)}>Show all jobs</Button>
            </Group>
          )}
        </Group>
        <Table.ScrollContainer minWidth={760}>
          <Table tabularNums verticalSpacing="sm">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Job</Table.Th>
                <Table.Th>CSV row</Table.Th>
                <Table.Th>Folder</Table.Th>
                <Table.Th>Status</Table.Th>
                <Table.Th>Result</Table.Th>
                <Table.Th>Submitted</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {jobList?.map((job) => (
                <Table.Tr key={job.id}>
                  <Table.Td>{job.id}</Table.Td>
                  <Table.Td>{job.csv_row}</Table.Td>
                  <Table.Td>
                    {job.path}
                    {job.batch_id && !batchId && (
                      <Button size="compact-xs" variant="subtle" ml="xs" onClick={() => setBatchId(job.batch_id)}>
                        CSV batch
                      </Button>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Badge variant="light" tt="capitalize" color={STATUS_COLOR[job.status]}>
                      {job.status}
                    </Badge>
                    <Text size="xs" c="dimmed">{job.stage} · attempt {job.attempt_count}</Text>
                  </Table.Td>
                  <Table.Td maw={420}>
                    {job.status === "failed" && <Text size="sm" c="red.4">{job.error}</Text>}
                    {job.status === "done" && job.series_id !== null && (
                      <Button size="compact-sm" variant="subtle" onClick={() => onOpen(job.series_id!)}>
                        Open in viewer
                      </Button>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" c="dimmed">{new Date(job.created_at).toLocaleString()}</Text>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
        {jobList?.length === 0 && <Text size="sm" mt="sm">No jobs yet. Index a folder or a CSV above.</Text>}
        {jobs.hasNextPage && (
          <Button variant="default" mt="sm" loading={jobs.isFetchingNextPage} onClick={() => jobs.fetchNextPage()}>
            Load older jobs
          </Button>
        )}
      </Paper>
    </Stack>
  );
}
