Is `get_user` safe to call from many threads at once? If it is not, fix it. Fetching a user is a slow network call,
so different users must still be fetched in parallel.
