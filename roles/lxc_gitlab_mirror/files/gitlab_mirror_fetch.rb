# frozen_string_literal: true

# gitlab-mirror-fetch: GitLab fetches an upstream repository into a project of the mirror, whenever
# gitlab-mirror-sync finds that there is something new.
#
# GitLab Community Edition imports a repository but does not keep it up to date afterwards: pull mirroring and
# continuous sync need a licence. So this runs inside GitLab (gitlab-rails runner, as GitLab's own user) and does for
# every change what GitLab's importers do once, with the code they use: Repository#fetch_as_mirror for the branches
# and tags, the LFS import services for LFS objects, the housekeeping service and the caches afterwards. Gitaly reads
# from the upstream straight into the project's repository: it takes the objects into quarantine, checks each one, and
# moves all branches and tags at once. Nothing is ever pushed anywhere, and nothing upstream deletes is deleted here.
#
# GitHub is asked with the token every time. It comes from the unit's credentials, is handed to GitLab for the one
# fetch, and is not stored in GitLab. One thing GitHub refuses a fine-grained token: the LFS files of repositories its
# account does not own, public or not. They are asked for without it only when the service says so (lfs_without_token).
#
# It answers on a Unix socket only gitlab-mirror-sync's group may open: one JSON object per connection each way.
#   {"do": "fetch", "project_id": 7, "url": "https://github.com/o/r.git", "default_branch": "main", "lfs": "new"}
#   {"do": "exists", "url": "https://codeberg.org/o/r.git"}
#   {"do": "check"}

require 'etc'
require 'json'
require 'socket'

class GitlabMirrorFetch
  Refused = Class.new(StandardError)

  REFS = %w[refs/heads/ refs/tags/].freeze
  BACKUP = 'refs/tags/mirror-backup/'
  # How Gitaly and git say that a and a/b cannot both be names, and where upstream's names are put to find out which.
  CONFLICT = /file directory conflict|exists; cannot create/
  # How git says that upstream names its objects by SHA-256 and the project's new, empty repository by SHA-1.
  OTHER_FORMAT = /mismatched algorithms/
  UPSTREAM = 'refs/mirror-upstream/'
  # How GitLab passes on that the LFS service of upstream does not accept who asks.
  LFS_REFUSED = /Error: (Forbidden|Unauthorized)/
  # What this needs of GitLab, asked for by name when it starts: a release that no longer has it is refused then, and
  # not in the middle of a run.
  NEEDS = {
    'Repository' => %i[fetch_as_mirror change_head expire_content_cache root_ref blob_at],
    'Gitlab::Git::Repository' => %i[list_refs write_ref delete_refs ancestor? branch_names_contains_sha
      find_remote_root_ref size remove],
    'Project' => %i[ensure_repository create_repository after_import],
    'Projects::LfsPointers::LfsObjectDownloadListService' => %i[each_list_item],
    'Projects::LfsPointers::LfsDownloadService' => %i[execute],
    'Projects::LfsPointers::LfsListService' => %i[execute],
    'Repositories::HousekeepingService' => %i[increment! needed? execute]
  }.freeze

  def initialize(group:, token:)
    @group = group
    @token = token
    @authorization = "Basic #{Base64.strict_encode64("x-access-token:#{token}")}"
  end

  def answer(line)
    request = Gitlab::Json.parse(line)
    result =
      case request['do']
      when 'fetch' then fetch(request)
      when 'exists' then exists(request)
      when 'check' then check
      else raise Refused, "unknown request #{request['do'].inspect}"
      end
    { 'ok' => true }.merge(result)
  rescue ActiveRecord::RecordNotFound
    { 'ok' => false, 'error' => 'no such project', 'gone' => true }
  rescue StandardError => e
    { 'ok' => false, 'error' => plain(e.message).last(1500) }
  end

  private

  def fetch(request)
    project = Project.find(request.fetch('project_id'))
    raise Refused, "#{project.full_path} is not a project of #{@group}" unless project.full_path.start_with?("#{@group}/")

    url = request.fetch('url')
    address = public_address(url)
    project.ensure_repository
    before = refs(project)
    stamp = Time.now.utc.strftime('%Y%m%dT%H%M%SZ')
    kept = fetch_into(project, url, address, before, stamp)
    after = refs(project)
    moved = after.reject { |name, oid| before[name] == oid || name.start_with?(BACKUP) }
    kept += keep_overwritten(project, before, moved, stamp, request['backup_skip_branches'] || [])

    project.repository.expire_content_cache
    head = point_head(project, url, request['default_branch'], after)
    all = before.empty? || request['lfs'] == 'all'
    wanted = request['lfs'] && (all || moved.any?)
    lfs, warnings = wanted ? fetch_lfs(project, url, head, all ? nil : moved.values, request) : ['', []]
    settle(project, before.empty?) if moved.any?

    {
      'moved' => moved.size, 'kept' => kept.size, 'empty' => after.empty?, 'default_branch' => plain(head.to_s),
      'commit' => after["refs/heads/#{head}".b].to_s, 'bytes' => stored(project), 'lfs' => lfs,
      'warnings' => warnings.first(5).map { |warning| plain(warning) } + (warnings.size > 5 ? ["and #{warnings.size - 5} more"] : [])
    }
  end

  # Whether a repository can be read at url: a link to a host other than GitHub is often dead, and a project is made
  # only for one that is not.
  def exists(request)
    url = request.fetch('url')
    { 'exists' => Gitlab::GitalyClient::RemoteService.exists?(url, resolved_address: public_address(url)) }
  rescue Gitlab::HTTP_V2::UrlBlocker::BlockedUrlError, GRPC::BadStatus => e
    { 'exists' => false, 'why' => plain(e.message).last(300) }
  end

  # GitLab has what the mirror relies on, and what its own monthly repository check found.
  def check
    missing = NEEDS.flat_map do |name, methods|
      type = name.safe_constantize
      type ? methods.reject { |method| type.method_defined?(method) }.map { |method| "#{name}##{method}" } : [name]
    end
    raise Refused, "GitLab #{Gitlab::VERSION} has no #{missing.join(', ')}: this release of the mirror does not fit it" if missing.any?

    unhealthy = Project.last_repository_check_failed.limit(500).map(&:full_path)
    { 'gitlab' => Gitlab::VERSION, 'unhealthy' => unhealthy.select { |path| path.start_with?("#{@group}/") } }
  end

  # The address url leads to, by the check GitLab's importers make: a repository's text must not be able to point the
  # mirror at the network it runs in. The fetch then goes to that address, whatever the name says a moment later.
  def public_address(url)
    checked, host = Gitlab::HTTP_V2::UrlBlocker.validate!(
      url, schemes: %w[https], ports: [443], allow_localhost: false, allow_local_network: false,
      dns_rebind_protection: true, deny_all_requests_except_allowed: false, outbound_local_requests_allowlist: [])
    host ? checked.hostname.to_s : ''
  end

  def authorization_for(url)
    URI.parse(url).host == 'github.com' ? @authorization : ''
  end

  def refs(project, prefixes = REFS)
    listed = project.repository.raw_repository.list_refs(prefixes, dynamic_timeout: Gitlab::GitalyClient.long_timeout)
    listed.to_h { |ref| [ref.name.b, ref.target] }
  end

  def read(project, url, address, refmap, prune: false)
    project.repository.fetch_as_mirror(url, refmap: refmap, forced: true, prune: prune,
      http_authorization_header: authorization_for(url), resolved_address: address)
  end

  # Fetches upstream's branches and tags over the project's. Returns the names that had to step aside for it.
  def fetch_into(project, url, address, before, stamp)
    read(project, url, address, %i[heads tags])
    []
  rescue StandardError => e
    if before.empty? && e.message.match?(OTHER_FORMAT)
      aside = []
      start_over_in_sha256(project)
    else
      aside = e.message.match?(CONFLICT) ? step_aside(project, url, address, before, stamp) : []
      raise if aside.empty?
    end
    read(project, url, address, %i[heads tags])
    aside
  end

  # A repository is one format or the other from its first moment, and nothing tells which one upstream is until it is
  # asked. The project's own is still empty: it is made again in upstream's.
  def start_over_in_sha256(project)
    project.repository.raw_repository.remove
    project.repository.expire_content_cache
    raise Refused, 'GitLab could not make a SHA-256 repository' unless project.create_repository(force: true, object_format: 'sha256')
  end

  # Git holds no two names of which one is a directory of the other. When upstream has replaced a with a/b, or the other
  # way round, the project's old name lives on as its backup tag only. Which name that is, only upstream's own list says.
  def step_aside(project, url, address, before, stamp)
    read(project, url, address, %W[refs/heads/*:#{UPSTREAM}heads/* refs/tags/*:#{UPSTREAM}tags/*], prune: true)
    theirs = refs(project, [UPSTREAM]).keys.to_set { |name| name.sub(UPSTREAM.b, 'refs/'.b) }
    directories = theirs.flat_map { |name| parents(name) }.to_set
    aside = before.keys.select do |name|
      !name.start_with?(BACKUP) && !theirs.include?(name) && (directories.include?(name) || parents(name).any? { |up| theirs.include?(up) })
    end
    aside.each { |name| keep(project, name, before.delete(name), stamp) }
    project.repository.raw_repository.delete_refs(*aside) if aside.any?
    aside
  ensure
    listed = refs(project, [UPSTREAM]).keys
    project.repository.raw_repository.delete_refs(*listed) if listed.any?
  end

  def parents(name)
    parts = name.split('/')
    (3...parts.size).map { |length| parts.first(length).join('/') }
  end

  # A tip that upstream overwrote, and that nothing else in the mirror leads to, is kept as a tag.
  def keep_overwritten(project, before, moved, stamp, skip)
    moved.keys.select do |name|
      old = before[name]
      next unless old && overwritten?(project.repository.raw_repository, name, old, moved[name], skip)

      keep(project, name, old, stamp)
      true
    end
  end

  def overwritten?(repository, name, old, new, skip)
    branch = name.delete_prefix('refs/heads/')
    return false if branch != name && skip.any? { |glob| File.fnmatch?(glob, branch) }
    return false if repository.ancestor?(old, new)

    # A tag that moves (latest, v1) loses nothing while a branch still has the commit it was on.
    branch != name || repository.branch_names_contains_sha(old, limit: 1).empty?
  rescue StandardError
    true
  end

  def keep(project, name, oid, stamp)
    project.repository.raw_repository.write_ref("#{BACKUP}#{stamp}/#{name.delete_prefix('refs/')}", oid)
  end

  # The project's default branch follows upstream's: as GitHub told the service, or as another host's HEAD says.
  def point_head(project, url, told, after)
    repository = project.repository
    head = told || remote_head(repository, url)
    head = %w[main master trunk develop].find { |name| after.key?("refs/heads/#{name}".b) } unless head && after.key?("refs/heads/#{head}".b)
    repository.change_head(head) if head && repository.root_ref != head
    head || repository.root_ref
  end

  def remote_head(repository, url)
    repository.raw_repository.find_remote_root_ref(url, authorization_for(url))
  rescue StandardError
    nil
  end

  # Fetches the LFS objects the mirror lacks. Returns '' when it has them all, else why not (refused, too-large or
  # failed), and what to say about it. The history is there without them, and the service asks for them again.
  def fetch_lfs(project, url, head, revisions, request)
    attributes = project.repository.blob_at(head, '.gitattributes') if head
    return ['', []] unless attributes&.data.to_s.include?('filter=lfs')

    limit = request['lfs_max_bytes'].to_i
    size = limit.zero? ? 0 : lfs_size(project, revisions)
    return ['too-large', ["LFS: #{size.fdiv(1.gigabyte).round(1)} GB of files, over the limit; not fetched"]] if size > limit

    problems = lfs_objects(project, url, revisions, request['lfs_without_token'])
    return ['refused', ['LFS: upstream refuses the mirror its LFS files']] unless problems

    [problems.any? ? 'failed' : '', problems]
  rescue StandardError => e
    ['failed', ["LFS: #{e.message}"]]
  end

  def lfs_size(project, revisions)
    Projects::LfsPointers::LfsListService.new(project, nil, { updated_revisions: revisions }.compact).execute.values.sum
  end

  # Has GitLab fetch them. Returns what went wrong with single ones, nil when upstream refuses to say where they are.
  def lfs_objects(project, url, revisions, without_token, authorization = authorization_for(url))
    problems = []
    wanted = { import_url: url, updated_revisions: revisions, http_authorization_header: authorization }
    Projects::LfsPointers::LfsObjectDownloadListService.new(project, nil, wanted.compact_blank).each_list_item do |object|
      result = Projects::LfsPointers::LfsDownloadService.new(project, object).execute
      problems << result[:message].to_s if result.is_a?(Hash) && result[:status] == :error
    end
    problems
  rescue Projects::LfsPointers::LfsObjectDownloadListService::LfsObjectDownloadListError => e
    raise unless e.message.match?(LFS_REFUSED)

    lfs_objects(project, url, revisions, false, '') if without_token && authorization.present?
  end

  # What the project takes up: its repository, and the LFS files it has.
  def stored(project)
    files = LfsObject.joins(:lfs_objects_projects).where(lfs_objects_projects: { project_id: project.id }).sum(:size)
    (project.repository.raw_repository.size * 1.megabyte).to_i + files.to_i
  end

  # What GitLab does itself after an import or a change: caches, statistics, housekeeping.
  def settle(project, first)
    project.after_import if first
    project.touch(:last_activity_at, :last_repository_updated_at)
    ProjectCacheWorker.perform_async(project.id, [], %w[repository_size lfs_objects_size])
    housekeeping = Repositories::HousekeepingService.new(project)
    housekeeping.increment!
    housekeeping.execute if housekeeping.needed?
  rescue Repositories::HousekeepingService::LeaseTaken
    nil # it is being looked after already
  end

  def plain(text)
    text.dup.force_encoding(Encoding::UTF_8).scrub('?').gsub(@token, '[token]').gsub(@authorization, '[token]')
  end
end

# The unit hands the token over as a credential: without one this file is being tested, not run.
if ENV.key?('CREDENTIALS_DIRECTORY')
  settings = Gitlab::Json.parse(File.read(ENV.fetch('GITLAB_MIRROR_CONFIG', '/etc/gitlab-mirror/config.json')))
  mirror = GitlabMirrorFetch.new(group: settings.fetch('group'),
    token: File.read(File.join(ENV.fetch('CREDENTIALS_DIRECTORY'), 'github-token')).strip)
  ready = mirror.answer('{"do": "check"}')
  abort "gitlab-mirror-fetch: #{ready['error']}" unless ready['ok']

  path = settings.fetch('fetch_socket')
  FileUtils.rm_f(path)
  server = UNIXServer.new(path)
  File.chown(nil, Etc.getgrnam(ENV.fetch('GITLAB_MIRROR_CLIENTS')).gid, path)
  File.chmod(0o660, path)
  puts "gitlab-mirror-fetch: ready in GitLab #{ready['gitlab']}"
  $stdout.flush

  loop do
    Thread.new(server.accept) do |connection|
      line = connection.gets
      connection.puts(JSON.generate(Rails.application.executor.wrap { mirror.answer(line) })) if line
    rescue IOError, SystemCallError => e
      warn "gitlab-mirror-fetch: the service hung up: #{e.message}"
    ensure
      connection.close
    end
  end
end
